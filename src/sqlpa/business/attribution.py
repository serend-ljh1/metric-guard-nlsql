"""
sqlpa.business.attribution
==========================
异常归因拆解 Agent（轻量版，不做血缘追踪）。

目标：当某指标的当期值相比上期有明显波动（涨/跌）时，把指标「按维度拆开」，
定位变化主要来自哪个维度（哪个品类/哪个州/订单量还是客单价），从而回答
"GMV 为什么跌了 30%"这类问题。

设计取舍（对齐 MVP 边界）：
- 不做元数据血缘、不做任务依赖采集。
- 归因方式是"维度对比"，不是"计算链路追踪"——同一指标查两次（当/上期），
  再按维度分组对比，找出对变化贡献最大的维度最值。
- 各维度查询相互独立 → 用 ThreadPoolExecutor 并行执行，降延迟。
- 纯确定性算术，不依赖 LLM 判断，结果可复核、不产生额外 token 成本。
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import sqlite3
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Sequence, Tuple

from .metric_config import BusinessConfig
from .sqlgen import metric_source
from .. import config as _config


def _now() -> datetime.date:
    """归因的时间基准日。

    关键：**不是系统当天**，而是数据基准日（见 config.data_asof）。
    否则「本月 / 上月」会解析到系统当月（如 2026-10），落在 Olist 真实数据窗口
    （2016-09~2018-10）之外 → 当期/上期永远查空，归因恒报"数据不足"。
    """
    return _config.data_asof()


def _shift_month(y: int, mo: int, k: int) -> Tuple[int, int]:
    """(年, 月) 平移 k 个月（k 可负）。"""
    total = y * 12 + (mo - 1) + k
    return total // 12, total % 12 + 1


def _month_span(y: int, mo: int) -> Tuple[datetime.date, datetime.date]:
    """整月区间 [当月 1 号, 下月 1 号)。"""
    ny, nm = _shift_month(y, mo, 1)
    return datetime.date(y, mo, 1), datetime.date(ny, nm, 1)


# 比较基期的两种口径：环比（上一期）与同比（去年同期）。
# 老师要求「同环比」，因此这里把"跟谁比"显式建模，而不是让调用方自己拼 previous_spec。
COMPARISON_MOM = "mom"
COMPARISON_YOY = "yoy"

_YOY_TOKENS = ("同比", "去年同期", "去年同月", "year over year", "year-over-year")


def comparison_mode(*hints: Optional[str]) -> str:
    """把外部传入的比较模式/文案归一成 ``"yoy"`` 或 ``"mom"``。

    兼容三种来源：显式参数（``"yoy"``/``"同比"``）、``previous_spec`` 里的同比词、
    用户问题原文里的「同比 / 比去年同期」。无法识别 → ``"mom"``（默认环比）。
    """
    for h in hints:
        s = str(h or "").strip().lower()
        if s in (COMPARISON_YOY, "同比", "year_over_year"):
            return COMPARISON_YOY
        if any(t in s for t in _YOY_TOKENS) or s == "yoy":
            return COMPARISON_YOY
    return COMPARISON_MOM


def _shift_year_date(d: datetime.date, k: int = -1) -> datetime.date:
    """日期平移 k 年；2/29 落到目标年的 2/28（平年），避免 ``replace`` 抛 ValueError。"""
    try:
        return d.replace(year=d.year + k)
    except ValueError:
        return d.replace(year=d.year + k, day=28)


def _year_ago_window(win: Tuple[datetime.date, datetime.date]) -> Tuple[datetime.date, datetime.date]:
    """把整段窗口平移到**去年同期**（端点各自平移一年，跨度保持不变）。"""
    return _shift_year_date(win[0]), _shift_year_date(win[1])


class TimeSpecError(ValueError):
    """无法识别的时间语义（fail-closed：绝不静默回落到"最近 30 天"）。"""


def _resolve_window(spec: str, asof: datetime.date) -> Tuple[datetime.date, datetime.date]:
    """把时间语义解析成日期区间 [start, end)；**相对时间词锚定 asof**（数据基准日）。

    支持：显式 `YYYY-MM` / `上上个月` / `上月|上个月` / `本月|这个月` / `最近N天`（含
    `前N天`）/ `去年同期`（同比词，按基准日滚动 30 天窗口平移一年）。
    无法识别 → **抛 TimeSpecError（fail-closed）**：此前这里静默回落"最近 30 天"，
    用户问"最近一年 / 2026Q1"时取数与归因会落在完全没问的窗口上——错误伪装成结果。
    """
    s = _config.canonical_time_spec(spec)
    m = re.fullmatch(r"(\d{4})[年\-](\d{1,2})月?", s)
    if m:
        return _month_span(int(m.group(1)), int(m.group(2)))
    # 注意顺序：「上上个月」里含子串「上个月」，必须先判"上上"。
    if "上上" in s:
        y, mo = _shift_month(asof.year, asof.month, -2)
        return _month_span(y, mo)
    if "上月" in s or "上个月" in s:
        y, mo = _shift_month(asof.year, asof.month, -1)
        return _month_span(y, mo)
    if "本月" in s or "这个月" in s:
        return _month_span(asof.year, asof.month)
    mm = re.search(r"(\d+)\s*天|最近(\d+)天", s)
    is_yoy = comparison_mode(s) == COMPARISON_YOY or "去年" in s
    if mm:
        n = int(mm.group(1) or mm.group(2))
        win = (asof - datetime.timedelta(days=n), asof)
        # 「去年同期 / 同比」与滚动窗口同现时以基准日同跨度平移一年（与 _prev_label 一致）。
        return _year_ago_window(win) if is_yoy else win
    if is_yoy:
        return _year_ago_window((asof - datetime.timedelta(days=30), asof))
    raise TimeSpecError(
        f"无法识别的时间语义「{spec}」：仅支持 YYYY-MM / 本月 / 上月 / 上上个月 / "
        f"最近N天 / 去年同期；不做「默认最近30天」的静默兜底，请给出明确时间范围")


def _quote(win: Tuple[datetime.date, datetime.date]) -> Tuple[str, str]:
    """日期区间 → 已加引号的 SQL 字面量。"""
    return "'" + win[0].isoformat() + "'", "'" + win[1].isoformat() + "'"


def _dim_label(cfg: BusinessConfig, dim: str, value) -> str:
    """维度取值的**展示名**：有配置用人话名（如 SP→圣保罗），无则回落原值。

    只用于文案（desc/图表/报告），不参与过滤取值 —— 过滤仍用原始代码。
    """
    d = cfg.dimensions.get(dim) if cfg else None
    return d.label(value) if d else str(value)


def _dim_name(cfg: BusinessConfig, dim: str) -> str:
    """维度中文名（有配置用配置名，无则回落维度 key）。"""
    d = cfg.dimensions.get(dim) if cfg else None
    return d.name if d else str(dim)


def _range_spec(spec: str, asof: Optional[datetime.date] = None) -> Tuple[str, str]:
    """把 '上月' / '本月' / '2018-06' 转成 (start,end) 已加引号的字面量。"""
    return _quote(_resolve_window(spec, asof or _now()))


def _previous_window(spec: str, asof: datetime.date,
                     comparison: str = COMPARISON_MOM) -> Tuple[datetime.date, datetime.date]:
    """当前时间窗的比较基期。

    默认**环比**：整月窗口退一个月；其余（最近N天）按同跨度平移。
    ``comparison="yoy"`` 时改为**同比**：整段窗口平移一年（去年同期）。
    """
    if comparison_mode(comparison, spec) == COMPARISON_YOY:
        return _year_ago_window(_resolve_window(spec, asof))
    s = _config.canonical_time_spec(spec)
    m = re.fullmatch(r"(\d{4})[年\-](\d{1,2})月?", s)
    if m:
        y, mo = _shift_month(int(m.group(1)), int(m.group(2)), -1)
        return _month_span(y, mo)
    if "上上" in s:
        y, mo = _shift_month(asof.year, asof.month, -3)
        return _month_span(y, mo)
    if "上月" in s or "上个月" in s:
        y, mo = _shift_month(asof.year, asof.month, -2)
        return _month_span(y, mo)
    if "本月" in s or "这个月" in s:
        y, mo = _shift_month(asof.year, asof.month, -1)
        return _month_span(y, mo)
    c0, c1 = _resolve_window(s, asof)
    span = (c1 - c0).days
    return c0 - datetime.timedelta(days=span), c1 - datetime.timedelta(days=span)


def _prev_label(spec: str, asof: datetime.date,
                comparison: str = COMPARISON_MOM) -> str:
    """"上一期"的**可展示且可再解析**的写法（同时作为 previous_spec 落进结果/工单）。

    约束：必须仍能被 `_resolve_window` 解析回正确区间（HITL 重跑验证会用它）。
    同比（comparison="yoy"）时：整月当期返回去年同期月份（如 2017-06）；
    滚动窗口（最近N天）返回「去年同期」，由 `_resolve_window` 按基准日同跨度解析。
    """
    if comparison_mode(comparison, spec) == COMPARISON_YOY:
        win = _resolve_window(spec, asof)
        if win[0].day == 1 and win[1] == _month_span(win[0].year, win[0].month)[1]:
            return f"{win[0].year - 1:04d}-{win[0].month:02d}"
        return "去年同期"
    s = _config.canonical_time_spec(spec)
    m = re.fullmatch(r"(\d{4})[年\-](\d{1,2})月?", s)
    if m:                                     # 显式月份 → 具体上月（如 2018-05）
        y, mo = _shift_month(int(m.group(1)), int(m.group(2)), -1)
        return f"{y:04d}-{mo:02d}"
    if "上上" in s:                           # 上上月 → 再退一个月（具体月份）
        y, mo = _shift_month(asof.year, asof.month, -3)
        return f"{y:04d}-{mo:02d}"
    if "上月" in s or "上个月" in s:
        return "上上个月"
    if "本月" in s or "这个月" in s:
        return "上月"
    mm = re.search(r"(\d+)\s*天", s)
    if mm:
        return f"前{int(mm.group(1))}天"
    return "上一期"


def _window_hint(win: Tuple[datetime.date, datetime.date],
                 asof: datetime.date) -> str:
    """"这段区间根本没被数据覆盖"的显式提示（而不是让用户对着空结果猜）。"""
    if win[0] > asof:
        return (f"该时间范围自 {win[0].isoformat()} 起，晚于数据窗口最新日 "
                f"{asof.isoformat()}，数据尚未覆盖。相对时间词（本月/上月）按"
                f"**数据最新日**解析，请改用数据窗口内的月份（如 2018-06）")
    return ""



def _scalar(db: sqlite3.Connection, sql: str) -> Optional[object]:
    try:
        row = db.execute(sql).fetchone()
        return row[0] if row else None
    except Exception:  # noqa: BLE001
        return None


def _scalar_checked(db: sqlite3.Connection,
                    sql: str) -> Tuple[Optional[object], Optional[str]]:
    """执行标量查询，返回 (值, 错误)。

    **区分"查询失败"与"无数据"**：失败返回 (None, 错误信息)，无数据返回 (None, None)。
    此前两者都返回 None，于是"SQL 执行失败"被静默当成"该期无数据"报给用户 ——
    明明是查询报错，却提示"当期/上期无结果"，掩盖了真正的问题。
    """
    try:
        row = db.execute(sql).fetchone()
        return (row[0] if row else None), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def _calendar_note(cur: Tuple[str, str], prev: Tuple[str, str],
                   change: float, change_pct: float) -> Optional[Dict]:
    """当月天数差异提示（不静默改判，只把"这段波动的多少来自天数"摆出来）。

    为什么必须有：单期环比在月度上天然受**月份长度**影响。README 曾引以为据的
    "2018-03 vs 2018-02 GMV +17.1% 超阈值"就是 2 月 28 天 vs 3 月 31 天造成的假象。
    这里给出按日均值归一后的波动与"天数可解释比例"，让使用者自己决定要不要告警，
    而不是由代码偷偷改阈值口径（那样会引入新的口径不透明）。
    """
    try:
        cs = datetime.date.fromisoformat(str(cur[0]).strip("'"))
        ce = datetime.date.fromisoformat(str(cur[1]).strip("'"))
        ps = datetime.date.fromisoformat(str(prev[0]).strip("'"))
        pe = datetime.date.fromisoformat(str(prev[1]).strip("'"))
    except Exception:  # noqa: BLE001
        return None
    cur_days = (ce - cs).days
    prev_days = (pe - ps).days
    if cur_days <= 0 or prev_days <= 0:
        return None
    # 日均口径下的波动（天数差异被消掉）
    cur_total = 1.0 + change_pct
    per_day_ratio = (cur_total / cur_days) / (1.0 / prev_days)
    per_day_pct = per_day_ratio - 1.0
    explained = 0.0
    if abs(change_pct) > 1e-9:
        explained = (change_pct - per_day_pct) / change_pct
    out = {
        "current_days": cur_days, "previous_days": prev_days,
        "per_day_change_pct": round(per_day_pct, 4),
        "explained_by_calendar": round(explained, 3),
    }
    if cur_days == prev_days:
        return out
    if explained >= 0.5:
        out["note"] = (
            f"当期 {cur_days} 天 vs 上期 {prev_days} 天：总波动 {change_pct * 100:+.1f}%，"
            f"按日均只有 {per_day_pct * 100:+.1f}% —— 该波动的大部分可由月份天数差异解释，"
            f"建议按日均或同比复核后再决定是否告警")
    elif explained <= -0.5:
        out["note"] = (
            f"当期 {cur_days} 天 vs 上期 {prev_days} 天：总波动 {change_pct * 100:+.1f}%，"
            f"但按日均是 {per_day_pct * 100:+.1f}% —— 天数差异**掩盖**了更大的日均波动，"
            f"不要因为总波动看起来小而忽略")
    return out


def _segment_values(cfg, db_path: str, metric, dim: str, start: str, end: str,
                    row_filters: Sequence[str] = ()) -> Dict:
    """按某维度取"指标按分段的取值"（每个分段一条；供权重指标复用）。"""
    frag = cfg.dimensions[dim].sql_fragment
    src = metric_source(cfg, metric, [dim])
    _check_row_filters(src, row_filters)
    sql = (f"SELECT {frag} AS d, {metric.metric_expr} AS v\n"
           f"{src}\n"
           f"{_time_where(metric.where_core, start, end, row_filters)}\nGROUP BY {frag}")
    conn = sqlite3.connect(db_path)
    try:
        return {row[0]: row[1] for row in conn.execute(sql).fetchall()}
    except Exception:  # noqa: BLE001
        return {}
    finally:
        conn.close()


def _ratio_decomposition(cfg, db_path: Optional[str], m, dims: List[str],
                         cur: Tuple[str, str], prev: Tuple[str, str],
                         prev_total, cur_total,
                         row_filters: Sequence[str] = ()) -> Optional[Dict]:
    """比率类指标的 **rate/mix 量价分解**（先验证再给结论）。

    比率 R = Σ(w_i·r_i)/Σ(w_i)：变化可拆成
      - rate effect：各分段自身比率的变化（权重取上期结构）
      - mix  effect：分段结构（权重占比）的变化（比率取上期值）
      - interaction：其余交叉项
    为什么必须**自校验**：权重指标一旦与该比率的分母不一致（where 口径不同、粒度不同），
    重建出的总值就对不上真实值；此时任何分解都是精致的错误，直接拒绝而不是给出去。
    """
    if not db_path or not getattr(m, "weight_metric", ""):
        return None
    wm = cfg.metrics.get(m.weight_metric)
    if wm is None:
        return None
    out: Dict = {}
    for dim in dims:
        try:
            r0 = _segment_values(cfg, db_path, m, dim, *prev, row_filters=row_filters)
            r1 = _segment_values(cfg, db_path, m, dim, *cur, row_filters=row_filters)
            w0 = _segment_values(cfg, db_path, wm, dim, *prev, row_filters=row_filters)
            w1 = _segment_values(cfg, db_path, wm, dim, *cur, row_filters=row_filters)
        except AttributionAccessError as e:
            out[dim] = {"valid": False, "reason": str(e)}
            continue
        if not r0 or not r1 or not w0 or not w1:
            out[dim] = {"valid": False, "reason": "分段数据不足，无法分解"}
            continue
        W0, W1 = sum(v or 0 for v in w0.values()), sum(v or 0 for v in w1.values())
        if not W0 or not W1:
            out[dim] = {"valid": False, "reason": "权重合计为 0，无法分解"}
            continue
        keys = set(r0) | set(r1) | set(w0) | set(w1)
        rec0 = sum((w0.get(k) or 0) * (r0.get(k) or 0) for k in keys) / W0
        rec1 = sum((w1.get(k) or 0) * (r1.get(k) or 0) for k in keys) / W1
        tol = max(1e-6, abs(float(prev_total or 0)) * 1e-3, abs(float(cur_total or 0)) * 1e-3)
        if abs(rec0 - float(prev_total or 0)) > tol or abs(rec1 - float(cur_total or 0)) > tol:
            out[dim] = {"valid": False, "weight_metric": wm.key,
                        "reason": f"权重指标「{wm.name}」与该比率的分母不一致"
                                  f"（重建 {rec0:.4f}/{rec1:.4f} vs 实际 "
                                  f"{prev_total}/{cur_total}），拒绝给出分解",
                        "reconstructed": [round(rec0, 4), round(rec1, 4)]}
            continue
        rate = sum((w0.get(k) or 0) / W0 * ((r1.get(k) or 0) - (r0.get(k) or 0)) for k in keys)
        mix = sum(((w1.get(k) or 0) / W1 - (w0.get(k) or 0) / W0) * (r0.get(k) or 0)
                  for k in keys)
        change = float(cur_total or 0) - float(prev_total or 0)
        out[dim] = {"valid": True, "weight_metric": wm.key,
                    "change": round(change, 4), "rate_effect": round(rate, 4),
                    "mix_effect": round(mix, 4),
                    "interaction": round(change - rate - mix, 4),
                    "denominator": [round(W0, 4), round(W1, 4)]}
    return out or None


class AttributionAccessError(PermissionError):
    """行级权限谓词无法在该查询的取数范围内生效（fail-closed，绝不放行未过滤的归因）。"""


def _resolve_row_filters(cfg, role: Optional[str],
                         row_filters: Optional[Sequence[str]]) -> List[str]:
    """解析本次归因要叠加的行级过滤谓词（与取数/编译链同一份权限配置）。

    显式传入 ``row_filters`` 优先；否则按 ``role`` 从
    ``cfg.permissions.roles[role].row_filters`` 读取（与 compiler 共用
    ``permissions.row_filter_clauses``）。两者都没有（内部脚本/评测/测试直接调用）
    → 空列表，等价于 analyst 的可见范围。
    """
    if row_filters is not None:
        return [str(c).strip() for c in row_filters if str(c).strip()]
    if not role:
        return []
    from .permissions import row_filter_clauses
    return row_filter_clauses(role, getattr(cfg, "permissions", None) or {})


def _check_row_filters(source_sql: str, row_filters: Sequence[str]) -> None:
    """谓词引用的表别名必须出现在该查询的 FROM/JOIN 里，否则**拒绝**。

    与 compiler._apply_row_filters 同一条 fail-closed 规则：行级过滤只能收紧、
    不能因为"这个指标没连那张表"而静默失效返回全量归因数据。
    """
    clauses = [str(c).strip() for c in (row_filters or ()) if str(c).strip()]
    if not clauses:
        return
    from .permissions import missing_row_filter_aliases
    missing = missing_row_filter_aliases(source_sql, clauses)
    if missing:
        raise AttributionAccessError(
            f"行级权限无法生效：过滤条件引用了查询中不存在的表别名 {missing}。"
            "该指标的归因取数范围无法收紧到本角色可见行，拒绝返回未过滤的归因结果。")


def _time_where(metric_core: str, start: str, end: str,
                extra_wheres: Sequence[str] = ()) -> str:
    """归因 WHERE：口径核心 + 额外谓词（行级过滤等）+ 时间窗。

    所有归因查询都必须经由这里，保证行级过滤和时间窗、口径核心在**同一份**
    WHERE 里（而不是各自拼字符串、漏掉某一类）。
    """
    parts = [metric_core] if metric_core not in ("", "1=1") else []
    parts.extend(str(w).strip() for w in (extra_wheres or ()) if str(w).strip())
    parts.append(f"o.order_purchase_timestamp >= {start} AND o.order_purchase_timestamp < {end}")
    return "WHERE " + " AND ".join(parts)


# ---------------------------------------------------------------- 显著性

def daily_series(cfg, db_path: str, m, start: str, end: str,
                 dims: Sequence[str] = (),
                 row_filters: Sequence[str] = ()) -> List[float]:
    """取指标的**日粒度序列**（只对可加指标有意义：日值之和 ≈ 期间总值）。

    row_filters：角色行级过滤（RLS-lite），必须与主归因同口径，否则显著性检验
    会拿全量序列去评判受限角色的波动。谓词无法在该查询生效时 fail-closed 抛错。
    """
    src = metric_source(cfg, m, list(dims))
    _check_row_filters(src, row_filters)
    sql = (f"SELECT DATE(o.order_purchase_timestamp) AS d, {m.metric_expr} AS v\n"
           f"{src}\n"
           f"{_time_where(m.where_core, start, end, row_filters)}\n"
           f"GROUP BY DATE(o.order_purchase_timestamp)")
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(sql).fetchall()
    except Exception:  # noqa: BLE001
        return []
    finally:
        conn.close()
    return [float(v) for _d, v in rows if v is not None]


def significance_test(current: Sequence[float], previous: Sequence[float],
                      alpha: float = 0.05) -> Dict:
    """日粒度均值差异的 **Welch z 检验**（近似，零依赖、零 token）。

    为什么需要一个统计护栏：单期环比只看 |change_pct| >= 阈值，而日间波动本身很大时，
    几个百分点的差异完全可能是噪声（尤其是"月度 31 天 vs 28 天"这种口径差）。
    这里用日序列的均值与方差做 Welch 检验（不假设等方差），p < alpha 才算"真实波动"。

    局限（必须一起说）：假设日之间独立、且分布近似正态；对强趋势/强周期数据是**保守估计的近似**，
    因此它只用来**抑制告警**（no false alarm），不用来"证明"波动存在。
    """
    if len(current) < 3 or len(previous) < 3:
        return {"tested": False, "reason": "有效天数不足（<3）"}
    m1, m0 = statistics.fmean(current), statistics.fmean(previous)
    v1, v0 = statistics.variance(current), statistics.variance(previous)
    se = math.sqrt(v1 / len(current) + v0 / len(previous))
    if se <= 0:
        return {"tested": False, "reason": "日序列无方差（数据退化）"}
    z = (m1 - m0) / se
    p = 2 * (1 - 0.5 * (1 + math.erf(abs(z) / math.sqrt(2))))
    return {"tested": True, "alpha": alpha, "z": round(z, 3), "p_value": round(p, 4),
            "is_significant": bool(p < alpha),
            "days": {"current": len(current), "previous": len(previous)},
            "daily_mean": {"current": round(m1, 4), "previous": round(m0, 4)},
            "note": "Welch z 检验（日粒度均值差异）；近似检验，仅用于抑制告警噪声"}


# ------------------------------------------------- 分段显著性（surprise）

def _surprise_conf() -> Tuple[float, int]:
    """显著性阈值与最少历史点数（settings.yaml 可调，缺省用默认值）。"""
    return (float(_config.get("attribution.surprise_z_threshold", 2.0)),
            int(_config.get("attribution.surprise_min_hist", 3)))


def _is_full_month(win: Tuple[datetime.date, datetime.date]) -> bool:
    """窗口是否为完整自然月（1 号 ~ 次月 1 号）。"""
    return (win[0].day == 1 and win[1].day == 1
            and 28 <= (win[1] - win[0]).days <= 31)


# ---- 分段显著性的历史月度序列缓存（只读；按库文件指纹 + SQL 文本自动失效）----
# 该历史聚合是全表 GROUP BY（全量 Olist 单维 ~1.8s），同一份库文件上同一条 SQL 的结果
# 在进程内不会变；库被替换/写入后 mtime_ns/size 改变 → 键变 → 自然失效。只缓存查询
# 结果（monthly 映射），不缓存任何结论；上限 64 条，超出整体清空（实现简单、无脏读风险）。
_SURPRISE_HISTORY_CACHE: Dict[tuple, Dict] = {}
_SURPRISE_HISTORY_LOCK = threading.Lock()
_SURPRISE_HISTORY_MAX = 64


def _db_file_signature(db: sqlite3.Connection) -> Optional[tuple]:
    try:
        row = db.execute("PRAGMA database_list").fetchone()
        path = row[2] if row and len(row) >= 3 else ""
        if not path:
            return None
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001 —— 取不到文件指纹就不走缓存
        return None


def _segment_surprise(cfg: BusinessConfig, db: sqlite3.Connection, metric, dim: str,
                      join_dims: List[str], delta: Dict,
                      cur_win: Tuple[datetime.date, datetime.date],
                      prev_win: Tuple[datetime.date, datetime.date],
                      comp: str,
                      extra_wheres: Optional[List[str]] = None,
                      row_filters: Sequence[str] = ()
                      ) -> Tuple[Optional[Dict[str, Dict]], Optional[str]]:
    """分段显著性：z = |分段 delta| ÷ 该分段**历史相邻月 delta** 的 pstdev。

    贡献量回答"谁动得多"，显著性回答"这段的波动对它自己的历史算不算异常"——
    两者正交：SP 跌 91k 可能在它自身历史波动之内（常规大段），
    MG 跌 60k 可能是 4σ（异常段）。诊断主因应优先看异常段。

    只在**整月环比**下给出：历史尺子必须是同口径的月度环比序列。
    同比只有 ~2 年历史、滚动窗口没有整月粒度，都算不出可信 std →
    返回 (None, 原因)，调用方把该维 surprise 置 None 并如实说明，不硬凑。

    返回 ({分段: {"z", "surprise", "hist_points", ...}}, None) 或 (None, 不支持的原因)。
    """
    if comp != COMPARISON_MOM:
        return None, "显著性仅支持环比口径（同比历史样本不足，算不出可信的月度波动尺子）"
    if not (_is_full_month(cur_win) and _is_full_month(prev_win)):
        return None, "显著性仅支持完整自然月窗口（滚动窗口没有整月粒度的历史序列）"
    z_thr, min_hist = _surprise_conf()
    frag = cfg.dimensions[dim].sql_fragment
    wheres = [metric.where_core] if metric.where_core not in ("", "1=1") else []
    wheres.extend(extra_wheres or [])
    # 行级过滤：历史月度序列也必须只看本角色可见的行（否则 z 值按全量历史标定）
    wheres.extend(str(c).strip() for c in (row_filters or ()) if str(c).strip())
    wheres.append(f"o.order_purchase_timestamp < '{cur_win[0].isoformat()}'")
    sql = (f"SELECT strftime('%Y-%m', o.order_purchase_timestamp) AS m, {frag} AS d, "
           f"{metric.metric_expr} AS v\n{metric_source(cfg, metric, join_dims)}\n"
           f"WHERE " + " AND ".join(wheres) + "\nGROUP BY m, d")
    # 历史序列只读缓存：键 = (库文件指纹, SQL 文本)。SQL 文本已覆盖指标表达式/口径/
    # 维度/路径与行级过滤，库文件指纹覆盖数据变更，两者都相同才命中。
    cache_key = None
    sig = _db_file_signature(db)
    monthly: Optional[Dict[str, Dict[str, float]]] = None
    if sig is not None:
        cache_key = (sig, sql)
        with _SURPRISE_HISTORY_LOCK:
            monthly = _SURPRISE_HISTORY_CACHE.get(cache_key)
    if monthly is None:
        try:
            rows = db.execute(sql).fetchall()
        except Exception as e:  # noqa: BLE001
            return None, f"历史序列查询失败：{e}"
        monthly = {}
        for mo, seg, v in rows:
            monthly.setdefault(seg, {})[mo] = float(v or 0.0)
        if cache_key is not None:
            with _SURPRISE_HISTORY_LOCK:
                if len(_SURPRISE_HISTORY_CACHE) >= _SURPRISE_HISTORY_MAX:
                    _SURPRISE_HISTORY_CACHE.clear()
                _SURPRISE_HISTORY_CACHE[cache_key] = monthly
    out: Dict[str, Dict] = {}
    for seg, d in delta.items():
        vals = monthly.get(seg, {})
        months = sorted(vals)
        hist = [vals[months[i + 1]] - vals[months[i]] for i in range(len(months) - 1)]
        if len(hist) < min_hist:
            out[seg] = {"z": None, "surprise": None, "hist_points": len(hist),
                        "note": f"历史环比点不足（{len(hist)}<{min_hist}），无法计算显著性"}
            continue
        std = statistics.pstdev(hist)
        if std <= 0:
            out[seg] = {"z": None, "surprise": None, "hist_points": len(hist),
                        "note": "历史环比无方差，z 不可定义"}
            continue
        z = abs(float(d)) / std
        out[seg] = {"z": round(z, 3), "surprise": bool(z >= z_thr),
                    "hist_points": len(hist), "hist_std": round(std, 4)}
    return out, None


def _annotate_surprise(cfg: BusinessConfig, db: sqlite3.Connection, metric,
                       result: Dict, base_join_dims: List[str],
                       cur_win: Tuple[datetime.date, datetime.date],
                       prev_win: Tuple[datetime.date, datetime.date],
                       comp: str,
                       path: Optional[List[Dict]] = None,
                       db_path: Optional[str] = None,
                       row_filters: Sequence[str] = ()
                       ) -> Tuple[Optional[Dict], List[Dict]]:
    """给 analyze/drill 结果的每个分段挂显著性标注（**只加字段，不改排序**）。

    - ``result["dims"][i]["surprise"]``：{分段: {z, surprise, hist_points}}；
      算不出时该维写 ``surprise_note`` 说明原因（同比/滚动窗/历史不足/查询失败）。
    - ``top_contributors`` 每条回挂 ``z_score`` / ``surprise``。
    - 返回 (surprise_meta, abnormal_drivers)：z≥阈值的分段按 |z| 降序（最多 10 条），
      供结论/工单/前端优先呈现"异常段"。

    性能：每个维度的历史月度序列是一条全表 GROUP BY（全量库单维 ~1.6s），
    串行跑两维会把 analyze 拖慢数倍。这里按维度**并行**（与维度拆解同一套
    「按文件路径开独立只读连接」的做法），不改变任何 SQL 或 z 值。
    延迟敏感场景可用 ``attribution.surprise_enabled=false`` 整层关闭（零额外开销）。
    """
    raw = _config.get("attribution.surprise_enabled", True)
    enabled = (raw if isinstance(raw, bool)
               else str(raw).strip().lower() not in ("false", "0", "no", "off"))
    if not enabled:
        result["surprise_disabled"] = True
        return None, []

    z_thr, min_hist = _surprise_conf()
    path_wheres: List[str] = []
    if path:
        from .compiler import render_filter
        for seg in path:
            d, v = seg.get("dim"), seg.get("value")
            if d in cfg.filter_templates:
                path_wheres.append(render_filter(cfg, d, v))

    tasks = []
    for row in result.get("dims") or []:
        dim = row.get("dim")
        if dim not in cfg.dimensions or not row.get("delta"):
            continue
        join_dims = list(dict.fromkeys([dim] + list(base_join_dims or [])))
        tasks.append((row, dim, join_dims))

    rf_list = [str(c).strip() for c in (row_filters or ()) if str(c).strip()]
    if rf_list:
        # fail-closed：逐维度检查行级过滤谓词的别名在该维度的 JOIN 上下文里是否存在；
        # 不能生效的维度明确跳过并写 reason，绝不拿全量历史序列充当该角色的显著性。
        checked = []
        for row, dim, join_dims in tasks:
            try:
                _check_row_filters(metric_source(cfg, metric, join_dims), rf_list)
                checked.append((row, dim, join_dims))
            except AttributionAccessError as e:
                row["surprise_note"] = str(e)
        tasks = checked

    def _one(task):
        row, dim, join_dims = task
        conn, own = db, False
        if db_path:
            try:
                conn = sqlite3.connect(db_path)
                own = True
            except Exception as e:  # noqa: BLE001
                return row, None, f"历史序列连接失败：{e}"
        try:
            seg_z, why = _segment_surprise(cfg, conn, metric, dim, join_dims,
                                           row["delta"], cur_win, prev_win, comp,
                                           path_wheres, row_filters=rf_list)
            return row, seg_z, why
        except Exception as e:  # noqa: BLE001
            # 单维失败只影响该维标注：显式给原因，不阻塞主归因、不让异常吞掉
            return row, None, f"历史序列计算失败：{e}"
        finally:
            if own:
                conn.close()

    if db_path and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(len(tasks), 8)) as ex:
            computed = list(ex.map(_one, tasks))
    else:
        computed = [_one(t) for t in tasks]

    abnormal: List[Dict] = []
    any_supported = False
    for row, seg_z, why in computed:
        dim = row.get("dim")
        if seg_z is None:
            row["surprise_note"] = why
            continue
        any_supported = True
        row["surprise"] = seg_z
        for seg, info in seg_z.items():
            if info.get("surprise"):
                d_val = row["delta"].get(seg)
                abnormal.append({"dim": dim, "dim_name": _dim_name(cfg, dim),
                                 "key": seg, "key_label": _dim_label(cfg, dim, seg),
                                 "delta": d_val, "z_score": info["z"],
                                 "desc": f"{_dim_name(cfg, dim)}「{_dim_label(cfg, dim, seg)}」"
                                         f"变化{(d_val or 0):+.2f}，"
                                         f"为自身历史波动的 {info['z']:.1f}σ"})
    seg_z_by_dim = {row.get("dim"): row.get("surprise") for row in result.get("dims") or []}
    for c in result.get("top_contributors") or []:
        info = (seg_z_by_dim.get(c.get("dim")) or {}).get(c.get("key"))
        if info:
            c["z_score"] = info.get("z")
            c["surprise"] = info.get("surprise")
    abnormal.sort(key=lambda x: x["z_score"], reverse=True)
    meta = None
    if any_supported:
        meta = {"z_threshold": z_thr, "min_hist_points": min_hist,
                "basis": "分段历史相邻月 delta 的 pstdev（仅整月环比窗口）",
                "note": "显著性是贡献量之外的第二把尺子：z≥阈值的分段标记为「异常段」，"
                        "不改变 |delta| 贡献量排序"}
    return meta, abnormal[:10]


def analyze(cfg: BusinessConfig, db: sqlite3.Connection, metric_key: str,
            current_spec: str, previous_spec: Optional[str] = None,
            dims: Optional[List[str]] = None,
            threshold_pct: float = 0.05,
            comparison: Optional[str] = None,
            role: Optional[str] = None,
            row_filters: Optional[Sequence[str]] = None) -> Dict:
    """归因拆解主入口。

    |change_pct| >= threshold 时才展开维度归因，否则只报波动。
    ``comparison`` 显式指定比较基期：``"yoy"`` 同比（去年同期）/ ``"mom"`` 环比（默认）。
    ``role`` / ``row_filters``：行级权限（RLS-lite）——与取数/编译链同一份谓词，
    注入到归因链的**每一条**查询（总额、维度拆解、量价分解、分段显著性、日序列门控）；
    谓词无法在该指标取数范围生效时 fail-closed 返回 ok=False，绝不给全量归因。
    """
    m = cfg.metrics.get(metric_key)
    if not m or db is None:
        return {"ok": False, "reason": "指标或数据库不可用"}

    dims = [d for d in (dims or ["dt"]) if d in cfg.dimensions]
    rf = _resolve_row_filters(cfg, role, row_filters)
    if rf:
        # 归因的所有查询共用 metric_source(cfg, m, dims) 这一套 FROM/JOIN 上下文
        # （总额、并按 dims 拆解、量价分解的比率指标），先统一校验行级过滤别名是否可生效。
        try:
            _check_row_filters(metric_source(cfg, m, dims), rf)
        except AttributionAccessError as e:
            return {"ok": False, "metric": metric_key, "metric_name": m.name,
                    "reason": str(e), "rls_blocked": True, "dims": []}
    asof = _now()
    comp = comparison_mode(comparison, previous_spec, current_spec)
    try:
        cur_win = _resolve_window(current_spec, asof)
        if previous_spec:
            prev_win = _resolve_window(previous_spec, asof)
            prev_spec = previous_spec
        else:
            prev_win = _previous_window(current_spec, asof, comp)
            prev_spec = _prev_label(current_spec, asof, comp)
    except TimeSpecError as e:
        # 无法识别的时间语义 → fail-closed 拒绝（不再静默落到"最近30天"查错窗口）
        return {"ok": False, "metric": metric_key, "metric_name": m.name,
                "reason": str(e), "time_spec_error": True, "dims": []}
    c0, c1 = _quote(cur_win)
    p0, p1 = _quote(prev_win)

    cur_total, cur_err = _scalar_checked(
        db, f"SELECT {m.metric_expr} AS v\n{metric_source(cfg, m, dims)}\n"
            f"{_time_where(m.where_core, c0, c1, rf)}")
    prev_total, prev_err = _scalar_checked(
        db, f"SELECT {m.metric_expr} AS v\n{metric_source(cfg, m, dims)}\n"
            f"{_time_where(m.where_core, p0, p1, rf)}")
    if cur_err or prev_err:
        # 查询**失败** ≠ 无数据：如实报错，不要伪装成"某期无结果"。
        return {"ok": False, "metric": metric_key, "metric_name": m.name,
                "reason": f"归因查询失败：{cur_err or prev_err}",
                "query_error": {"current": cur_err, "previous": prev_err},
                "current_spec": current_spec, "previous_spec": prev_spec,
                "comparison": comp, "dims": []}
    if cur_total is None or prev_total is None:
        # "哪一期没数据"必须说清楚，否则用户只能对着"归因失败"猜。
        missing = []
        if cur_total is None:
            missing.append(f"当期「{current_spec}」{cur_win[0].isoformat()}~"
                           f"{cur_win[1].isoformat()} 无数据")
        if prev_total is None:
            label = "去年同期" if comp == COMPARISON_YOY else "上期"
            missing.append(f"{label}「{prev_spec}」{prev_win[0].isoformat()}~"
                           f"{prev_win[1].isoformat()} 无数据")
        hint = _window_hint(cur_win, asof) or _window_hint(prev_win, asof)
        return {"ok": False, "metric": metric_key, "metric_name": m.name,
                "reason": "；".join(missing) or "归因查询失败（当期或上期无结果）",
                "current_spec": current_spec, "previous_spec": prev_spec,
                "comparison": comp,
                "window": {"current": [cur_win[0].isoformat(), cur_win[1].isoformat()],
                           "previous": [prev_win[0].isoformat(), prev_win[1].isoformat()],
                           "asof": asof.isoformat()},
                "hint": hint, "dims": []}

    change = float(cur_total) - float(prev_total)
    change_pct = change / float(prev_total) if float(prev_total) else 0.0
    is_abnormal = abs(change_pct) >= threshold_pct

    result = {
        "ok": True, "metric": metric_key, "metric_name": m.name,
        "current_total": cur_total, "previous_total": prev_total,
        "change": change, "change_pct": round(change_pct, 4),
        "is_abnormal": is_abnormal,
        "comparison": comp,
        "current_spec": current_spec, "previous_spec": prev_spec,
        "dims": [], "top_contributors": [],
    }
    cal = _calendar_note((c0, c1), (p0, p1), change, change_pct)
    if cal:
        result["calendar"] = cal
    if not is_abnormal or not dims:
        return result

    # ---- 并行维度拆解：各维度当期/上期查询互不依赖 ----
    # sqlite3 连接默认 check_same_thread=True，不能跨线程复用；因此每个
    # worker 从 db 文件路径独立只读连接，才能真正并行（否则子线程执行会抛
    # ProgrammingError 被吞掉，维度全是空）。
    try:
        db_path = db.execute("PRAGMA database_list").fetchone()[2]
    except Exception:  # noqa: BLE001
        db_path = None

    def _split(dim: str, start: str, end: str) -> Tuple[Dict, Optional[str]]:
        frag = cfg.dimensions[dim].sql_fragment
        sql = (f"SELECT {frag} AS d, {m.metric_expr} AS v\n{metric_source(cfg, m, dims)}\n"
               f"{_time_where(m.where_core, start, end, rf)}\nGROUP BY {frag}")
        if not db_path:
            return {}, None
        wc = sqlite3.connect(db_path)
        try:
            return {row[0]: row[1] for row in wc.execute(sql).fetchall()}, None
        except Exception as e:  # noqa: BLE001
            # 失败要带错误返回给调用方（记入 dim_errors），不要静默回 {}。
            return {}, str(e)
        finally:
            wc.close()

    dim_results: Dict[str, Tuple[Dict, Dict]] = {}
    dim_errors: Dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(len(dims), 8)) as ex:
        futures = {ex.submit(_split, d, c0, c1): (d, "cur") for d in dims}
        futures.update({ex.submit(_split, d, p0, p1): (d, "prev") for d in dims})
        for f in futures:
            d, tag = futures[f]
            cur_map, prev_map = dim_results.get(d, ({}, {}))
            data, err = f.result()
            if err:
                dim_errors[d] = err
            if tag == "cur":
                dim_results[d] = (data, prev_map)
            else:
                dim_results[d] = (cur_map, data)

    contributors = []
    for d in dims:
        cur_map, prev_map = dim_results[d]
        delta = {}
        all_keys = set(cur_map) | set(prev_map)
        for k in all_keys:
            cv = float(cur_map.get(k, 0.0))
            pv = float(prev_map.get(k, 0.0))
            delta[k] = round(cv - pv, 4)
        row = {"dim": d, "current": cur_map, "previous": prev_map, "delta": delta}
        if d in dim_errors:
            # 该维度查询失败 → 显式标注，避免其空结果被误读成"该维度没波动"。
            row["error"] = dim_errors[d]
        result["dims"].append(row)
        if delta:
            top_key, top_delta = max(delta.items(), key=lambda kv: abs(kv[1]))
            contributors.append(
                {"dim": d, "dim_name": _dim_name(cfg, d),
                 "key": top_key, "key_label": _dim_label(cfg, d, top_key),
                 "delta": top_delta,
                 "pct_of_change": round(top_delta / change, 4) if change else 0.0,
                 "desc": f"{_dim_name(cfg, d)}「{_dim_label(cfg, d, top_key)}」变化{top_delta:+.2f}"})
    result["top_contributors"] = sorted(contributors, key=lambda x: abs(x["delta"]), reverse=True)
    if dim_errors:
        result["dim_errors"] = dim_errors

    # ---- 守恒自检：分段之和对不上总变化就**该维度**不许说"占波动 X%" ----
    # 比率/均值类指标天然对不上（数学不成立）；可加指标也可能是某个维度没覆盖全部行
    # （NULL 分段、新出现的分段、一对多重复计数）。两种情况下把占比写进结论/报告/告警都是错的，
    # 因此按**维度**降级：坏维度只影响它自己，好维度（如按州）照常给占比。
    checks = {}
    for row in result["dims"]:
        chk = _additivity_check(change, row["delta"])
        row.update({"delta_sum": chk["delta_sum"], "uncovered": chk["uncovered"],
                    "additive": chk["additive"]})
        checks[row["dim"]] = chk
    for c in result["top_contributors"]:
        chk = checks.get(c.get("dim"), {"additive": True})
        if chk["additive"]:
            c["pct_reliable"] = True
            continue
        c["pct_of_change"] = None
        c["pct_reliable"] = False
        c["pct_note"] = "该维度分段之和不等于总变化，占比不适用"
    unreliable = [d for d, chk in checks.items() if not chk["additive"]]
    result["contribution_reliable"] = not unreliable
    result["additivity_checks"] = checks

    # 比率/均值类指标：分段 delta 不成占比，但可以给**量价/结构分解**（先重建校验再给结论）
    dec = _ratio_decomposition(cfg, db_path, m, dims, (c0, c1), (p0, p1),
                               prev_total, cur_total, row_filters=rf) if unreliable else None
    if dec:
        result["ratio_decomposition"] = dec

    if unreliable:
        dim_names = "、".join(cfg.dimensions[d].name if d in cfg.dimensions else d
                            for d in unreliable)
        has_dec = any(v.get("valid") for v in (dec or {}).values())
        tail = ("；已改用量价/结构分解（见 ratio_decomposition）" if has_dec
                else "；该维度未声明可用的权重指标，故只给分段对照")
        result["contribution_note"] = (
            f"「{m.name}」是比率/均值类指标，按「{dim_names}」的分段变化之和天然不等于总变化，"
            f"故该维度的贡献只作分段对照、不给出「占波动」" + tail if not is_additive(m) else
            f"维度「{dim_names}」未覆盖全部行（或存在一对多重复计数），分段之和不等于总变化，"
            f"该维度的贡献占比降级为参照")
    # 显式暴露"维度拆解不可用"的原因：并行拆解需要按库文件路径独立开只读连接
    # （sqlite3 连接不能跨线程复用）。内存库（:memory:）没有文件路径，拆解会静默为空——
    # 这种静默失败最容易被误读成"该维度没波动"，因此在这里标注出来。
    if dims and not db_path:
        result["dims_skipped_reason"] = (
            "维度拆解需要文件型数据库（并行查询按文件路径开新连接）；"
            "当前连接无文件路径（如 :memory:），故 dims 为空")

    # ---- 分段显著性标注（只加字段，|delta| 贡献量排序不变）----
    surprise_meta, abnormal = _annotate_surprise(cfg, db, m, result, dims,
                                                 cur_win, prev_win, comp,
                                                 db_path=db_path, row_filters=rf)
    if surprise_meta:
        result["surprise_meta"] = surprise_meta
    if abnormal:
        result["abnormal_drivers"] = abnormal

    # ---- 统计护栏（放在最后：此处 db_path 与时间窗都已就绪）----
    # 只在"可加指标 + 判定异常"时计算，且只用于**抑制**噪声告警，不用来"证明"波动存在。
    if is_abnormal and is_additive(m) and db_path:
        try:
            sig = significance_test(
                daily_series(cfg, db_path, m, c0, c1, row_filters=rf),
                daily_series(cfg, db_path, m, p0, p1, row_filters=rf))
            if sig.get("tested"):
                result["significance"] = sig
        except AttributionAccessError as e:
            # 日序列查询（无维度上下文）无法施加行级过滤 → 不能拿全量序列做检验，明确说明
            result["significance_note"] = f"统计门控未计算：{e}"
        except Exception:  # noqa: BLE001
            pass
    return result


def _deterministic_summary(base: str, top_lines: List[str]) -> str:
    """确定性兜底点评：不依赖 LLM，保证永远有输出、可复核。"""
    if not top_lines:
        return base + "本次波动未达维度拆分要求，暂无显著主因。"
    return base + "主要来自：\n" + "\n".join(top_lines)


# ---------------------------------------------------------------- 可加性

def is_additive(metric) -> bool:
    """该指标在维度上是否**可加**（分段变化之和 == 总变化）。

    为什么必须区分：维度贡献 = 「各分段当期值 − 上期值」，这对 SUM 类成立；
    对比率/均值类**在数学上不成立**。反例（AOV 按州）：
        上期 SP 2 单×50=100、RJ 1 单×50=50 → AOV 50
        当期 SP 3 单×50=110、RJ 1 单×40=40 → AOV 37.5
    分段 delta = +10 / −10（合计 0），而真实变化是 −12.5 —— 报"主因 SP 占波动 −80%"
    是纯粹的错。所以比率/均值类指标不做"占比"表述，只做分段对照。

    判定顺序：配置显式声明 additive → 否则按表达式启发式（含 "/" 或 AVG( 视为不可加）。
    注意这只是**先验**，且刻意不把 COUNT(DISTINCT ...) 一律判为不可加——按"州"这类**划分型维度**
    时它是可加的，是否真的可加由数据侧的守恒自检（_additivity_check）决定。
    """
    explicit = getattr(metric, "additive", None)
    if explicit is not None:
        return bool(explicit)
    expr = (getattr(metric, "metric_expr", "") or "").upper()
    if "/" in expr or "AVG(" in expr:
        return False
    return True


def _additivity_check(change: float, delta: Dict) -> Dict:
    """数据侧守恒自检：分段变化之和是否等于总变化（确定性、零 token）。"""
    s = sum(float(v) for v in delta.values())
    uncovered = change - s
    tol = max(1e-6, abs(change) * 1e-6)
    return {"delta_sum": round(s, 4), "uncovered": round(uncovered, 4),
            "additive": abs(uncovered) <= tol}


# ---------------------------------------------------------------- 多轮下钻

def drill(cfg: BusinessConfig, db: sqlite3.Connection, metric_key: str,
          current_spec: str, path: List[Dict], next_dims: Optional[List[str]] = None,
          previous_spec: Optional[str] = None, threshold_pct: float = 0.05,
          comparison: Optional[str] = None,
          role: Optional[str] = None,
          row_filters: Optional[Sequence[str]] = None) -> Dict:
    """**逐层下钻**：沿某个维度值继续拆解，回答"为什么这个州跌了"。

    真实分析是一条链，而不是单点：
        GMV 跌了 → 主因是州 SP（占 52%）
        → 那 SP 为什么跌？按品类拆 → 某品类占 68%
        → 是单量少了还是客单价低了？按乘法因子拆

    Args:
        path: 已经下钻的路径，形如 [{"dim":"state","value":"SP"}]。
              每层都会变成一个过滤条件叠加到查询上。
        next_dims: 本层要拆的维度（默认取该指标支持、且不在 path 里的维度）。

    Returns:
        与 analyze 同构的结果，另附 `path`（下钻路径）与 `next_dims`（可继续拆的维度），
        便于 UI/对话层提示"还可以往哪拆"。
    """
    m = cfg.metrics.get(metric_key)
    if not m:
        return {"ok": False, "reason": f"未知指标 {metric_key}"}
    used = {p.get("dim") for p in (path or [])}
    # 注意：显式传 next_dims=[] 表示"本层不拆任何维度"，不能被 `or` 当成未传。
    cand = list(next_dims) if next_dims is not None \
        else [d for d in m.support_dims if d not in used]

    # ---- 行级权限（RLS-lite，fail-closed）----
    # 下钻查询有两套 JOIN 上下文：路径合计（仅路径维度）与逐维拆分（路径维度 + 候选维度）。
    # 两套都必须能施加行级过滤，否则拒绝（不能对受限角色返回全量下钻数据）。
    rf = _resolve_row_filters(cfg, role, row_filters)
    path_dims = [seg.get("dim") for seg in (path or [])
                 if seg.get("dim") in cfg.dimensions]
    if rf:
        try:
            _check_row_filters(metric_source(cfg, m, path_dims), rf)
            if cand:
                _check_row_filters(metric_source(
                    cfg, m, list(dict.fromkeys(path_dims + list(cand)))), rf)
        except AttributionAccessError as e:
            return {"ok": False, "metric": metric_key, "metric_name": m.name,
                    "reason": str(e), "rls_blocked": True, "path": list(path or []),
                    "path_desc": " → ".join(
                        f"{_dim_name(cfg, p.get('dim'))}={_dim_label(cfg, p.get('dim'), p.get('value'))}"
                        for p in (path or [])) or "（全局）",
                    "dims": [], "top_contributors": [], "next_dims": cand}

    # 把下钻路径变成过滤条件：f"{dim} = '{value}'"
    # 复用 compiler 的过滤渲染，保证与主查询同一套写法
    from .compiler import render_filter

    def _path_where(start: str, end: str) -> List[str]:
        """当前下钻路径 + 行级过滤 + 时间窗的 WHERE 片段（拆分查询与路径合计共用）。"""
        wheres = [m.where_core] if m.where_core not in ("", "1=1") else []
        for seg in (path or []):
            d, v = seg.get("dim"), seg.get("value")
            if d in cfg.filter_templates:
                wheres.append(render_filter(cfg, d, v))
        wheres.extend(rf)      # 行级过滤：与取数/analyze 同一份谓词
        wheres.append(f"o.order_purchase_timestamp >= {start} AND "
                      f"o.order_purchase_timestamp < {end}")
        return wheres

    def _split_for(dim: str):
        """在当前下钻路径的约束下，按 dim 拆当期/上期（返回 (映射, 错误)）。"""
        def _q(start: str, end: str) -> Tuple[Dict, Optional[str]]:
            frag = cfg.dimensions[dim].sql_fragment
            # 路径过滤条件可能引用需要 JOIN 的表（如按 category 过滤时 WHERE 里有 p.），
            # 因此 JOIN 注入必须同时考虑"当前拆分维度 + 路径里被过滤的维度"，
            # 否则会生成引用了未注入别名（如 p.）的 SQL，被 except 吞掉后错当"没波动"。
            join_dims = list(dict.fromkeys(
                [dim] + [seg.get("dim") for seg in (path or [])
                         if seg.get("dim") in cfg.dimensions]))
            sql = (f"SELECT {frag} AS d, {m.metric_expr} AS v\n"
                   f"{metric_source(cfg, m, join_dims)}\nWHERE " + " AND ".join(_path_where(start, end)) +
                   f"\nGROUP BY {frag}")
            return _exec_map(db, sql)
        return _q

    def _path_total(start: str, end: str) -> Tuple[float, Optional[str]]:
        """路径整体（不拆维度）的指标合计，用于算"该段占路径波动多少"。

        为什么必须单独查一次：分段占比的分母是**路径总变化**（如"SP 州整体跌了多少"），
        不是全局总变化 —— 否则"某品类占 SP 波动 X%"会被写成占全国波动，口径就错了。
        """
        join_dims = [seg.get("dim") for seg in (path or [])
                     if seg.get("dim") in cfg.dimensions]
        sql = (f"SELECT {m.metric_expr} AS v\n"
               f"{metric_source(cfg, m, join_dims)}\nWHERE " + " AND ".join(_path_where(start, end)))
        try:
            row = db.execute(sql).fetchone()
            return float(row[0] or 0.0), None
        except Exception as e:  # noqa: BLE001
            return 0.0, str(e)

    asof = _now()
    comp = comparison_mode(comparison, previous_spec, current_spec)
    try:
        cur_win = _resolve_window(current_spec, asof)
        if previous_spec:
            prev_win = _resolve_window(previous_spec, asof)
            prev_spec = previous_spec
        else:
            prev_win = _previous_window(current_spec, asof, comp)
            prev_spec = _prev_label(current_spec, asof, comp)
    except TimeSpecError as e:
        return {"ok": False, "metric": metric_key, "metric_name": m.name,
                "reason": str(e), "time_spec_error": True, "path": list(path or []),
                "dims": [], "top_contributors": [], "next_dims": cand}
    c0, c1 = _quote(cur_win)
    p0, p1 = _quote(prev_win)

    out = {
        "ok": True, "metric": metric_key, "metric_name": m.name,
        "comparison": comp,
        "current_spec": current_spec, "previous_spec": prev_spec,
        "path": list(path or []),
        "path_desc": " → ".join(
            f"{_dim_name(cfg, p.get('dim'))}={_dim_label(cfg, p.get('dim'), p.get('value'))}"
            for p in (path or [])) or "（全局）",
        "dims": [], "top_contributors": [], "next_dims": cand,
    }
    if not cand:
        out["note"] = "已无可继续拆解的维度"
        return out

    # 路径整体波动：分段占比的分母（口径 = 该下钻路径内的总变化，而非全局）
    _cur_total, _ = _path_total(c0, c1)
    _prev_total, _ = _path_total(p0, p1)
    path_change = round(_cur_total - _prev_total, 4)
    out["path_change"] = path_change

    contributors = []
    dim_errors: Dict[str, str] = {}
    for dim in cand:
        fn = _split_for(dim)
        cur_map, cur_err = fn(c0, c1)
        prev_map, prev_err = fn(p0, p1)
        err = cur_err or prev_err
        if err:
            dim_errors[dim] = err
        delta = {k: round(float(cur_map.get(k, 0.0)) - float(prev_map.get(k, 0.0)), 4)
                 for k in (set(cur_map) | set(prev_map))}
        row = {"dim": dim, "current": cur_map, "previous": prev_map, "delta": delta}
        if err:
            row["error"] = err
        out["dims"].append(row)
        if delta:
            k, d = max(delta.items(), key=lambda kv: abs(kv[1]))
            # 贡献占比 + 守恒自检：与 analyze 同一套判据（可加口径才给"占波动 X%"，否则显式降级）。
            # 这让下钻结论能区分"定位到的主因"与"真的解释了大部分波动的主因"——
            # 正是 62.5% top-1 里那 9 条"靶点本就不支配"所对应的表达能力缺口。
            chk = _additivity_check(path_change, delta)
            contrib = {"dim": dim, "dim_name": _dim_name(cfg, dim),
                       "key": k, "key_label": _dim_label(cfg, dim, k),
                       "delta": d,
                       "pct_of_change": round(d / path_change, 4) if path_change else 0.0,
                       "pct_reliable": bool(chk["additive"]),
                       "desc": f"{_dim_name(cfg, dim)}「{_dim_label(cfg, dim, k)}」变化{d:+.2f}"}
            if not chk["additive"]:
                contrib["pct_of_change"] = None
                contrib["pct_note"] = "该维度分段之和不等于路径总变化，占比不适用"
            contributors.append(contrib)
    out["top_contributors"] = sorted(contributors, key=lambda x: abs(x["delta"]), reverse=True)
    if dim_errors:
        out["dim_errors"] = dim_errors

    # ---- 分段显著性标注（路径内历史尺子；只加字段，不改排序）----
    path_dims = [s.get("dim") for s in (path or []) if s.get("dim") in cfg.dimensions]
    try:
        _surp_db_path = db.execute("PRAGMA database_list").fetchone()[2]
    except Exception:  # noqa: BLE001
        _surp_db_path = None
    surprise_meta, abnormal = _annotate_surprise(cfg, db, m, out, path_dims,
                                                 cur_win, prev_win, comp,
                                                 path=path, db_path=_surp_db_path,
                                                 row_filters=rf)
    if surprise_meta:
        out["surprise_meta"] = surprise_meta
    if abnormal:
        out["abnormal_drivers"] = abnormal
    return out


def _exec_map(db: sqlite3.Connection, sql: str) -> Tuple[Dict, Optional[str]]:
    """执行"维度->值"查询，返回 (映射, 错误)。

    失败时把错误一并返回，由调用方记入 dim_errors —— 而不是静默返回 {}
    让"维度查询失败"被误当成"该维度没波动"（这正是历史 bug 的根因之一）。
    """
    try:
        return {row[0]: row[1] for row in db.execute(sql).fetchall()}, None
    except Exception as e:  # noqa: BLE001
        return {}, str(e)


def next_drill_suggestion(result: Dict) -> Optional[Dict]:
    """给出"下一步该往哪拆"的建议：取当前贡献最大的维度值作为下钻目标。"""
    contrib = (result.get("top_contributors") or [])
    if not contrib:
        return None
    top = contrib[0]
    return {"dim": top.get("dim", ""), "value": top.get("key", ""), "delta": top.get("delta", 0.0),
            "pct_of_change": top.get("pct_of_change"),
            "pct_reliable": top.get("pct_reliable", True),
            "hint": f"可继续下钻：{top.get('dim', '')}={top.get('key', '')}"}


# ---------------------------------------------------------------- 决策层（真 Agent）

# 指标 → 可疑的乘法因子构成（用于"单量×客单价"式因子分解）。
# 保持最小显式映射，避免无端为每个指标臆造代数关系。
_FACTOR_MAP = {
    "gmv": [("order_count", "订单量"), ("aov", "客单价")],
}


def is_factor_question(question: str) -> bool:
    """**策略门控**：当前问题是否在问"乘法因子"（量价分解 / 因子贡献）。

    为什么需要门控，而不是把选择权整体交给 LLM：
    实测（26 场景决策评测）把 factorize 的决定权完全交给 LLM 时，它会把
    "本月全国GMV是多少"这类**根本没在问量价**的问题也判成 factorize（过度应用），
    整体命中率反而低于规则基线。根因是当时的 prompt 写了一句
    "若指标是 gmv/成交/销售额，优先考虑 factorize"——那是指令级偏置。

    正确的分工是：**代码判定"这个动作在此语境下是否可用"（策略），
    LLM 在允许范围内做语义判断（判断）**。本函数就是那个策略门。

    判据（关键：提到"单量/客单价"**不等于**在问量价因果）：
      - 显式因子词：因子 / 分解 / 拆解 / 拆开 / 乘积 / 量价
      - 贡献构成词：贡献 / 构成
      - 量价二选一：出现"单量类"与"客单价类"两组词之一，且用"还是/哪个"做比较
        （例如"是订单少了还是客单低了"）
    反例（应判 False，属 drill 而非 factorize）：
      - "那订单量下滑主要出在哪个州？"  只在问**按哪个维度**定位，不是量价分解
      - "最近30天日均订单量多少？"      只是在看一个数
      - "各月客单价趋势如何？"          只是在看趋势
      - "本月全国GMV是多少？"           只是在看一个数
    """
    q = str(question or "")
    vol = any(k in q for k in ("单量", "订单量", "销量", "订单数", "订单少了", "订单多"))
    price = any(k in q for k in ("客单价", "单价", "每单", "客单"))
    # 显式因子词（"拆解/分解/因子"这类，本身已表达因子意图）
    if any(k in q for k in ("因子", "分解", "拆解", "乘积", "量价")):
        return True
    # 贡献 / 构成
    if any(k in q for k in ("贡献", "构成")):
        return True
    # 量价二选一：需"比较"语义（"是订单少了还是客单低了"）
    if vol and price and any(k in q for k in ("还是", "哪个", "哪一个", "孰")):
        return True
    # "拆" + 因子词共现（"拆开看…单量和客单价"）——注意必须同时有因子词，
    # 否则"拆开看哪个品类拖累"会被误判（那是 drill，不是量价分解）
    if "拆" in q and (vol or price):
        return True
    return False


def _contribution_scattered(att: Dict, spread_frac: float = 0.6) -> bool:
    """判断维度贡献是否"分散"：主因占波动比例低于阈值视为分散，需主动换维度再拆。"""
    top = (att.get("top_contributors") or [])
    if not top:
        return False
    share = top[0].get("pct_of_change")
    # 比率/均值类指标：占比不适用（analyze 显式置 None）。绝不能 abs(None)——
    # 否则 decide_drill 会抛错、把整条归因链打断（实测 AOV + 追问 + LLM 即此故障）。
    # 占比未知 ≠ 占比很小，故不判为"分散"。
    if share is None:
        return False
    return abs(float(share)) < spread_frac


def _valid_llm_drill_target(att: Dict, dim, value, cfg: Optional[BusinessConfig] = None
                             ) -> Optional[str]:
    """校验 LLM 给出的下钻目标 (dim, value)；合法返回 None，否则返回拒绝原因。

    LLM 只负责"挑一个方向"，挑出来的目标必须落在**登记白名单**内：
      1. dim 必须是语义层登记的维度 + 该指标 support_dims 支持 + 有路径过滤模板
         （否则 drill 会静默跳过不认识的维度/不给过滤，把全局结果当作子集返回）；
      2. 该维度已经在本轮归因结果里拆过 → value 必须是真实分段 key；
      3. 该维度没拆过但配置声明了取值域（dimension.labels / filter_values）→ 也要落在取值域内。
    值仍由 compiler.render_filter 做字面量转义，本函数只负责白名单判定。
    """
    if not isinstance(dim, str) or not dim.strip():
        return "dim 必须是非空字符串"
    if not isinstance(value, str) or not value.strip():
        return "value 必须是非空字符串"
    if len(value) > 100:
        return "value 过长"
    if cfg is not None:
        if dim not in cfg.dimensions:
            return f"维度「{dim}」未在语义层登记"
        if dim not in (cfg.filter_templates or {}):
            return f"维度「{dim}」没有可用的路径过滤模板"
        m_cfg = cfg.metrics.get(att.get("metric") or "")
        if m_cfg is not None and m_cfg.support_dims and dim not in m_cfg.support_dims:
            return f"指标「{m_cfg.key}」不支持按维度「{dim}」拆解"
    row = next((r for r in (att.get("dims") or [])
                if isinstance(r, dict) and r.get("dim") == dim), None)
    if row is not None:
        keys = set((row.get("delta") or {}).keys())
        if keys and value not in keys:
            return f"取值「{value}」不在维度「{dim}」的当期/上期真实分段内"
    elif cfg is not None:
        d = cfg.dimensions.get(dim)
        labels = getattr(d, "labels", None) or {}
        fv = (((cfg.matcher_keywords or {}).get("filter_values") or {}).get(dim) or [])
        domain = {str(x) for x in labels.keys()} | {str(x) for x in fv}
        if domain and value not in domain:
            return f"取值「{value}」不在维度「{dim}」的登记取值域内"
    return None


def _valid_llm_switch_dim(att: Dict, dim, cfg: Optional[BusinessConfig] = None) -> Optional[str]:
    """校验 LLM 给出的换维目标；合法返回 None，否则返回拒绝原因。"""
    if not isinstance(dim, str) or not dim.strip():
        return "dim 必须是非空字符串"
    if cfg is not None:
        if dim not in cfg.dimensions:
            return f"维度「{dim}」未在语义层登记"
        m_cfg = cfg.metrics.get(att.get("metric") or "")
        if m_cfg is not None and m_cfg.support_dims and dim not in m_cfg.support_dims:
            return f"指标「{m_cfg.key}」不支持按维度「{dim}」拆解"
    return None


def decide_drill(att: Dict, question: str, llm=None,
                 cfg: Optional[BusinessConfig] = None) -> Dict:
    """Agent 决策"下一步该往哪拆"（真 Agent 决策，规则兜底）。

    返回 {"action": "drill" | "switch_dim" | "factorize" | "none",
          "reason": str, "decision_source": "llm" | "rule", **action 特有字段}。
      - drill      命中追问且主因清晰 → 沿主因维度值下钻
      - switch_dim 命中追问但贡献分散 → 主动换一个维度再拆（自主决策）
      - factorize  判断指标可疑由乘法因子构成（单量×客单价）→ 因子分解
      - none       无追问 / 无显著贡献

    三层职责（见 is_factor_question 与 evaluation/eval_decisions.py 的说明）：
      1. 策略门控（确定性）：量价问题只可能走 factorize，且由规则直接给出；
      2. 规则地板（确定性）：**没有追问语气就不是一次追问** —— 用户在看一个数/做对比，
         不该被"顺手拆一下"，这一层直接 none，不花 token 也不引入 LLM 的抖动；
      3. LLM 判断（花 token）：真实的追问（"为什么/那…呢/继续/换个角度"）里，
         "往哪儿拆、要不要换讲法"才是判断力该出场的地方；LLM 选的 dim/value
         必须过白名单校验（见 `_valid_llm_drill_target`），越界回退规则建议。
    """
    top = (att.get("top_contributors") or [])
    q = str(question or "")
    from .intent import has_followup_tone
    followup_tone = has_followup_tone(q)

    def _rule() -> Dict:
        if not top:
            return {"action": "none", "reason": "无显著维度贡献", "decision_source": "rule"}
        reason = f"贡献主因：{top[0].get('desc')}"
        # 门控放行 + 确实在问量价 → factorize 是规则就能给出的合法首选。
        # 注意：此前因子分解只能靠 LLM 自己"想到"，一旦把偏置从 prompt 拿掉，
        # 规则给出的 none/drill 会直接返回，factorize 分支永远走不到（实测
        # LLM 完全没被调用、结果等于规则基线）。所以这里必须在规则层也认这个动作。
        if is_factor_question(q):
            return {"action": "factorize", "reason": reason + "；用户在问量价/因子，做乘法分解。",
                    "decision_source": "rule"}
        if followup_tone:
            if _contribution_scattered(att):
                return {"action": "switch_dim", "dim": top[0].get("dim", ""),
                        "reason": reason + "；贡献分散，建议换维度再拆。", "decision_source": "rule"}
            nxt = next_drill_suggestion(att)
            if nxt and nxt.get("dim"):
                return {"action": "drill", "path": [{"dim": nxt["dim"], "value": nxt["value"]}],
                        "reason": reason, "decision_source": "rule"}
        return {"action": "none", "reason": "无追问语气，不做下钻", "decision_source": "rule"}

    rule = _rule()
    # 确定性短路 1：门控放行 + 规则已认定在问乘法因子 → 直接 factorize，不消耗 LLM。
    # 这一步是"规则"的地盘（量价判定是确定性语义，不需要 LLM 再判一次）。
    factor_allowed = is_factor_question(q)
    if rule.get("action") == "factorize":
        return rule
    # 确定性短路 2：没有追问语气 = 用户只是在看数/做对比。
    # 这类问题规则已经能给出确定答案（none），交给 LLM 只会引入"顺手多拆一层"的
    # 过拆风险（实测 LLM 会把"本月全国GMV是多少"这类问题主动下钻），
    # 因此不花这次 token。"要不要继续动手"在无追问语气时不是判断题。
    if not followup_tone:
        return rule
    if llm is None:
        return rule

    def _contrib_line(c: Dict) -> str:
        # 比率/均值类指标的占比不适用（pct_of_change 显式为 None）→ 不写"占 X%"，
        # 否则 abs(None) 会抛错（实测 AOV + 追问 + LLM 正是崩在这里）。
        share = c.get("pct_of_change")
        tail = f"（占 {abs(share) * 100:.0f}%）" if share is not None else "（占比不适用）"
        return f"- {c.get('desc', '')}" + tail

    contrib_lines = "\n".join(_contrib_line(c) for c in top[:4]) or "无显著维度拆分。"
    suggestion = next_drill_suggestion(att)
    # 策略门控：只有"在问乘法因子"时才允许 factorize（见 is_factor_question 说明）
    factor_rule = ("- factorize: 仅当用户在问订单量/客单价这类**乘法因子**时可选\n"
                   if factor_allowed else
                   "- factorize: 【本问不允许】用户并未在问订单量×客单价这类乘法因子\n")
    prompt = (
        "你是归因分析 Agent。用户上一轮看到某指标波动，现在继续追问。"
        "由你决定'下一步该拆哪儿'。可选动作：\n"
        "- drill: 沿某个维度值下钻一层（给出 dim/value）\n"
        "- switch_dim: 换一个维度重新拆（当前贡献分散时）\n"
        f"{factor_rule}"
        "- none: 用户没有要继续分析的意思（例如只是在看某个数/做对比）→ 选 none\n"
        f"指标波动与维度贡献：\n{contrib_lines}\n"
        f"当前下一步建议：{suggestion or '无'}\n"
        f"用户追问：{q}\n"
        "判据提示：不要因为指标是 GMV 就默认做因子分解——要看**用户问的是不是量价/因子**。"
        "若用户只是要某个数或做对比，应选 none。\n"
        "只输出 JSON：{\"action\":\"drill\"|\"switch_dim\"|\"factorize\"|\"none\","
        "\"dim\":\"维度key\",\"value\":\"维度值\",\"reason\":\"你的判断理由\"}"
    )
    try:
        text = llm.complete(prompt).strip().strip("`").removeprefix("json").removeprefix("JSON")
        obj = json.loads(text)
    except Exception:
        return rule
    action = obj.get("action")
    if action not in ("drill", "switch_dim", "factorize", "none"):
        return rule
    # 门控兜底：LLM 若越界选了 factorize，回退到规则建议的动作
    if action == "factorize" and not factor_allowed:
        fb = dict(rule)
        fb["reason"] = (f"[策略门控] 本问未涉及乘法因子（量价），"
                        f"LLM 的 factorize 判定被拒，回退规则建议。原判据："
                        f"{(obj.get('reason') or '')[:60]}")
        fb["decision_source"] = "rule"
        fb["gated_from"] = "factorize"
        return fb
    out = {"action": action, "reason": obj.get("reason") or rule.get("reason") or "",
           "decision_source": "llm"}
    if action == "drill":
        nxt = next_drill_suggestion(att) or {}
        _dim, _val = obj.get("dim"), obj.get("value")
        if _dim is None and _val is None:
            # LLM 未显式指定目标 → 沿用确定性建议（不是越界）
            out["path"] = [{"dim": nxt.get("dim") or top[0].get("dim", ""),
                            "value": nxt.get("value") or top[0].get("key", "")}]
        else:
            why = _valid_llm_drill_target(att, _dim, _val, cfg=cfg)
            if why:
                # 白名单门控：LLM 选的 dim/value 越界/不存在 → 拒绝该步，回退规则建议
                fb = dict(rule)
                fb["reason"] = (f"[白名单门控] LLM 下钻目标被拒（{why}），回退规则建议。"
                                f"原判据：{(obj.get('reason') or '')[:60]}")
                fb["decision_source"] = "rule"
                fb["gated_from"] = "drill"
                return fb
            out["path"] = [{"dim": _dim, "value": _val}]
    elif action == "switch_dim":
        _dim = obj.get("dim")
        if _dim is None or (isinstance(_dim, str) and not _dim.strip()):
            out["dim"] = top[0].get("dim", "")
        else:
            why = _valid_llm_switch_dim(att, _dim, cfg=cfg)
            if why:
                fb = dict(rule)
                fb["reason"] = (f"[白名单门控] LLM 换维目标被拒（{why}），回退规则建议。"
                                f"原判据：{(obj.get('reason') or '')[:60]}")
                fb["decision_source"] = "rule"
                fb["gated_from"] = "switch_dim"
                return fb
            out["dim"] = _dim
    return out


def factorize(cfg: BusinessConfig, db: sqlite3.Connection, metric_key: str,
              current_spec: str, previous_spec: Optional[str] = None,
              comparison: Optional[str] = None,
              role: Optional[str] = None,
              row_filters: Optional[Sequence[str]] = None) -> Dict:
    """乘法因子分解：把指标变化拆给构成它的因子（如 GMV=订单量×客单价）。

    三部分分摊（对差异做微积分分解）：
        因子A贡献 = B基期 × ΔA；因子B贡献 = A基期 × ΔB；交互项 = ΔA × ΔB。
    回报每个因子的 当期/上期/变化/变化率/占总变动占比，可直接回答"跌来自单量还是客单价"。
    ``role`` / ``row_filters``：行级权限谓词必须同时作用于主指标与每个因子指标，
    任一因子无法施加行级过滤即整体拒绝（否则会把全量因子与受限角色混着比）。
    """
    factors = _FACTOR_MAP.get(metric_key)
    if not factors:
        return {"ok": False,
                "reason": f"指标 {metric_key} 未定义乘法因子（当前仅支持 {list(_FACTOR_MAP)}）"}
    m = cfg.metrics.get(metric_key)
    if not m:
        return {"ok": False, "reason": "未知指标"}

    rf = _resolve_row_filters(cfg, role, row_filters)
    if rf:
        for _k in [metric_key] + [k for k, _ in factors]:
            _fm = cfg.metrics.get(_k)
            if _fm is None:
                continue
            try:
                _check_row_filters(metric_source(cfg, _fm, []), rf)
            except AttributionAccessError as e:
                return {"ok": False, "metric": metric_key, "metric_name": m.name,
                        "reason": str(e), "rls_blocked": True}

    def _total(k: str, start: str, end: str):
        fm = cfg.metrics.get(k)
        if fm is None:
            return None
        sql = (f"SELECT {fm.metric_expr} AS v\n{metric_source(cfg, fm, [])}\n"
               f"{_time_where(fm.where_core, start, end, rf)}")
        return _scalar(db, sql)

    asof = _now()
    comp = comparison_mode(comparison, previous_spec, current_spec)
    try:
        cur_win = _resolve_window(current_spec, asof)
        if previous_spec:
            prev_win = _resolve_window(previous_spec, asof)
            prev_spec = previous_spec
        else:
            prev_win = _previous_window(current_spec, asof, comp)
            prev_spec = _prev_label(current_spec, asof, comp)
    except TimeSpecError as e:
        return {"ok": False, "metric": metric_key, "metric_name": m.name,
                "reason": str(e), "time_spec_error": True}
    c0, c1 = _quote(cur_win)
    p0, p1 = _quote(prev_win)

    cur_gmv = _scalar(db, f"SELECT {m.metric_expr} AS v\n{metric_source(cfg, m, [])}\n"
                          f"{_time_where(m.where_core, c0, c1, rf)}")
    prev_gmv = _scalar(db, f"SELECT {m.metric_expr} AS v\n{metric_source(cfg, m, [])}\n"
                           f"{_time_where(m.where_core, p0, p1, rf)}")
    if cur_gmv is None or prev_gmv is None:
        return {"ok": False, "reason": "指标当期或上期无结果"}

    values = []
    for k, label in factors:
        c = _total(k, c0, c1)
        p = _total(k, p0, p1)
        if c is None or p is None:
            return {"ok": False, "reason": f"因子指标 {k} 无当期或上期结果，无法分解"}
        values.append((k, label, float(c), float(p)))

    # ---- 通用 N 因子分摊（不再假定恰好 2 个因子）----
    # 因子 i 的**主效应** = 该因子变化 × 其余全部因子**基期值**的乘积；
    # 交互项 = 总变化 − Σ主效应，覆盖二阶及以上交叉项，保证 Σ(主效应)+交互 恒等于总变化。
    # 该约定在 N=2 时退化为经典写法（B基期×ΔA、A基期×ΔB、ΔA×ΔB），对 N>2 同样严格守恒。
    dGmv = float(cur_gmv) - float(prev_gmv)
    n = len(values)
    changes = [float(v[2]) - float(v[3]) for v in values]
    contribs: List[float] = []
    for i in range(n):
        others_prev = 1.0
        for j in range(n):
            if j != i:
                others_prev *= float(values[j][3])
        contribs.append(changes[i] * others_prev)
    interaction = dGmv - sum(contribs)

    def _share(x: float) -> float:
        return round(x / dGmv, 4) if dGmv else 0.0

    factors_out = [
        {"factor": values[i][0], "label": values[i][1],
         "current": float(values[i][2]), "previous": float(values[i][3]),
         "change": round(changes[i], 4),
         "change_pct": round(changes[i] / float(values[i][3]), 4) if float(values[i][3]) else 0.0,
         "contribution": round(contribs[i], 4), "share": _share(contribs[i])}
        for i in range(n)
    ]
    main = max(((values[i][0], contribs[i]) for i in range(n)),
               key=lambda t: abs(t[1]))[0] if any(changes) else "无"
    return {
        "ok": True, "metric": metric_key, "metric_name": m.name,
        "comparison": comp,
        "current_spec": current_spec, "previous_spec": prev_spec,
        "current_total": cur_gmv, "previous_total": prev_gmv,
        "change": round(dGmv, 4),
        "change_pct": round(dGmv / float(prev_gmv), 4) if float(prev_gmv) else 0.0,
        "formula": " × ".join(str(v[1]) for v in values),
        "main_factor": main,
        "factors": factors_out,
        "interaction": {"contribution": round(interaction, 4), "share": _share(interaction)},
    }


def summarize(result: Dict, llm=None) -> str:
    """把归因结果转成业务人员能看懂的话。

    LLM 从"只写 SQL"扩到治理面：这里由 llm.complete() 把时间/波动/主因维度生成为
    自然语言点评；llm 缺失或调用失败时退回确定性拼接（可复核、零额外风险）。
    """
    if not result.get("ok"):
        return "归因未完成。"

    metric_name = result.get("metric_name", result.get("metric", ""))
    cur = result.get("current_total")
    prev = result.get("previous_total")
    change = result.get("change", 0.0)
    change_pct = result.get("change_pct", 0.0)
    contrib = result.get("top_contributors") or []

    top_lines = [f"- {c.get('desc', c.get('key', ''))}" +
                 (f"（占波动 {abs(c.get('pct_of_change', 0)) * 100:.0f}%）"
                  if c.get("pct_of_change") else "")
                 for c in contrib[:3]]
    base_label = "去年同期" if result.get("comparison") == COMPARISON_YOY else "上期"
    base = (f"{metric_name} 当期 {cur}、{base_label} {prev}，"
            f"波动 {change:+.2f}（{change_pct * 100:+.1f}%）。")
    # 维度查询失败必须如实说明：否则用户会把"某维度没结果"误读成"该维度没波动"。
    errs = result.get("dim_errors") or {}
    if errs:
        base += ("【注意】维度查询失败，未参与归因：" +
                 "；".join(f"{d}（{str(e)[:60]}）" for d, e in errs.items()) + "。")
    # 异常段（显著超出自身历史波动）：诊断主因的优先候选，确定性拼进结论。
    # 无异常段（或窗口不支持显著性）时本段不加，文案与旧版逐字一致。
    ab = result.get("abnormal_drivers") or []
    if ab:
        base += ("其中显著异常的分段：" + "；".join(c["desc"] for c in ab[:3]) + "。")

    if llm is not None:
        prompt = ("你是业务归因分析助手。把以下结构化数据写成一句业务人员能看懂的话："
                  "说明波动方向与主要成因，末尾附一句行动建议。不要提 SQL、不要讲口径怎么算。\n"
                  + base + "\n主要贡献维度：\n"
                  + ("\n".join(top_lines) if top_lines else "数据不足，无显著维度拆分。"))
        try:
            text = llm.complete(prompt).strip()
            return text or _deterministic_summary(base, top_lines)
        except Exception:  # noqa: BLE001 —— LLM 失败不阻塞归因输出
            return _deterministic_summary(base, top_lines)

    return _deterministic_summary(base, top_lines)


def notify_anomaly(cfg: BusinessConfig, result: Dict,
                   path: Optional[str] = None, summary: Optional[str] = None) -> Optional[str]:
    """归因异常闭环：把异常写入 HITL 队列并关联指标负责人。

    仅当 result["is_abnormal"] 时入队；返回新 HITL record_id，否则 None。
    这是 ClosureAgent 的落地：发现异常 → 推送负责人（owner）→ 人工在 HITL 处理 → 验证关闭。
    summary 为 AI（归因总结）预先生成的分析草稿，会写入工单的 ai_note，审核人可直接查看。
    """
    if not result.get("ok") or not result.get("is_abnormal"):
        return None
    m = cfg.metrics.get(result["metric"])
    owner = m.owner if m and hasattr(m, "owner") else "未指定"
    top = result.get("top_contributors") or []

    reason_lines = [f"{result['metric_name']} 波动 {result['change']:+.2f} "
                    f"({result['change_pct'] * 100:+.1f}%)，超过阈值需关注"]
    for c in top[:3]:
        # 比率/均值类指标的占比不适用（None）→ 不写占比，避免 abs(None) 抛错。
        share = c.get("pct_of_change")
        tail = f"（占{abs(share) * 100:.0f}%）" if share is not None else ""
        z = c.get("z_score")
        z_tail = f"（{z:.1f}σ）" if c.get("surprise") and z is not None else ""
        reason_lines.append(f"  - {c['desc']}{tail}{z_tail}")
    ab = result.get("abnormal_drivers") or []
    if ab:
        reason_lines.append("显著异常分段：" + "、".join(
            f"{c['dim_name']}「{c['key_label']}」({c['z_score']:.1f}σ)" for c in ab[:5]))
    comp_label = "同比" if result.get("comparison") == COMPARISON_YOY else "环比"
    reason_lines.append(f"比较口径: {comp_label}；当期范围: {result.get('current_spec')}；"
                        f"负责人: {owner}")

    from sqlpa.business.hitl import enqueue
    return enqueue(
        # 工单文本带上比较口径：`hitl.verify()` 重跑时据此还原同比/环比，
        # 否则同比工单会被按环比重跑，验证结论与报警时的口径不一致。
        user_input=f"指标异常归因：{result['metric']} 波动（{comp_label}）",
        matched_metric=result["metric"], generated_sql="",
        reject_reason="\n".join(reason_lines), role="admin",
        path=path, owner=owner, ai_note=summary or "",
        # 结构化带上时间窗与维度：`hitl.verify()` 要按它们**重跑**该指标来判定是否真的恢复
        time_spec=result.get("current_spec") or "",
        dims=list(result.get("dims") and [d.get("dim") for d in result["dims"]] or []),
    )