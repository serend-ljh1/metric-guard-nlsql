"""
sqlpa.business.compiler
=======================
语义层编译器：把「指标 + 维度 + 过滤」规格**确定性**编译成 SQL。

产品定位（本模块是主路径，不是兜底）：
    自然语言 → 意图解析 → 【QuerySpec】→ 本编译器 → SQL
命中语义层时，**LLM 完全不在 SQL 生成路径上**：公式来自配置、SQL 由代码拼装。
好处是可审计、零口径漂移、零 token、毫秒级，且结果可标注"口径已认证"。

口径外的问题（未命中指标 / 组合不受支持）**一律明确拒绝**：系统不提供自由 SQL 生成能力，
不存在"降级生成未认证 SQL"的兜底路径（该链路已整体移除）。

支持的派生指标（derived）：
  - ratio@a/b  ：两个基础指标之比（如 freight_rate = 运费/GMV，各算各的、再相除）
  - share      ：占整体比例（当前口径值 / 同期不带分组的总值）

过滤取值支持三种形态：标量（等值）、列表（集合/或）、`{"op","value"}`（显式算子）。
**算子名 → SQL 记号必须来自配置白名单**（`filter_ops`/`metric_ops`），
所以"意图层/LLM"既改不了公式，也无法把任意 SQL 片段送进查询。
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .metric_config import BusinessConfig, Metric
from .sqlgen import JoinInjectionError, inject_dim_joins, tables_of
from .. import config as _config

# 时间粒度：把基础维度 dt 按粒度转成对应 SQL 表达式
TIME_GRAINS: Dict[str, str] = {
    "day": "DATE(o.order_purchase_timestamp)",
    "week": "strftime('%Y-W%W', o.order_purchase_timestamp)",
    "month": "strftime('%Y-%m', o.order_purchase_timestamp)",
    "quarter": ("strftime('%Y', o.order_purchase_timestamp) || '-Q' || "
                "CAST((CAST(strftime('%m', o.order_purchase_timestamp) AS INTEGER) + 2) / 3 AS INTEGER)"),
}


class CompileError(ValueError):
    """规格不合法（不支持的指标/维度组合等）→ 上层据此走降级或拒绝。"""


# JOIN 子句里跟在表名后的"非别名"关键字（用于区分 `JOIN t ON ...` 与 `JOIN t x ON ...`）
_JOIN_STOPWORDS = {"on", "using", "where", "group", "order", "left", "right", "inner",
                   "outer", "join", "and", "or", "limit", "having", "as"}


@dataclass
class QuerySpec:
    """语义层查询规格：意图解析的输出，编译器的输入。

    过滤取值支持三种形态（向后兼容：老调用只传标量）：
      - 标量            → 等值（默认算子 eq）
      - list/tuple      → 集合（算子 in，语义是"或"）
      - {"op":名,"value":值} → 显式算子（lt/gt/lte/gte/ne/between/in/nin…）

    **算子名到 SQL 记号的映射必须来自配置白名单**（`filter_ops`），规格里只出现算子名。
    这样"用户/意图层"永远无法把任意 SQL 片段送进查询 —— 与值一样，算子也走白名单，
    只是白名单在配置里而不是在代码里。
    """
    metric: str
    dims: List[str] = field(default_factory=list)
    filters: List[Tuple[str, object]] = field(default_factory=list)
    time_grain: Optional[str] = None   # day/week/month/quarter；仅当 dims 含 dt 时生效
    top: int = 0                       # >0 时按指标降序取前 N
    # 对本指标自身表达式施加的聚合后过滤（HAVING），如"语言数 > 2"的每组筛选。
    # 元素为 (算子名, 值)，算子同样取配置白名单（`metric_ops`）。
    having: List[Tuple[str, object]] = field(default_factory=list)
    # 多指标并列：意图层按**题面并列顺序**给出全部已登记指标 key；编译器按
    # **配置登记顺序**输出列（确定性、与措辞解耦，避免"列序由模型/问句决定"）。
    # 单指标时留空即可（向后兼容）；含 derived（ratio@/share@）一律拒绝。
    metrics: List[str] = field(default_factory=list)
    # 跨指标 HAVING：组内筛选作用在**另一个已登记指标**上（如返回总人口、
    # 但按平均寿命 > 72 筛组）。只能填 cfg.metrics 里的 key，表达式由配置给出。
    having_metric: Optional[str] = None


@dataclass
class CompiledQuery:
    """编译产物：SQL + 可追溯的口径信息（产品要展示给人看的就是这些）。"""
    sql: str
    metric_key: str
    metric_name: str
    metric_expr: str
    dims: List[str]
    filters: Dict[str, str]
    sources: List[str]              # 用到的表，产品上展示"数据来源"
    derived: Optional[Dict] = None  # 派生指标信息（ratio/share）
    certified: bool = True          # 口径来自配置 → 已认证
    owner: str = ""
    version: str = ""
    # 多指标编译：输出列顺序（按配置登记顺序）与每个 key 的**配置原式**。
    # 供取数链对每一列逐列跑公式护栏，而不是只校验第一列。
    metric_keys: List[str] = field(default_factory=list)
    metric_exprs: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict:
        out = {
            "sql": self.sql, "metric": self.metric_key, "metric_name": self.metric_name,
            "metric_expr": self.metric_expr, "dims": self.dims, "filters": self.filters,
            "sources": self.sources, "derived": self.derived,
            "certified": self.certified, "owner": self.owner, "version": self.version,
        }
        if self.metric_keys:
            out["metric_keys"] = self.metric_keys
            out["metric_exprs"] = self.metric_exprs
        return out


# ---------------------------------------------------------------- 基础工具

def _quote(v) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _render_value(value) -> str:
    # 数值不加引号：`IndepYear < '1930'` 依赖 SQLite 的类型亲和性才能正确比较，
    # 换个方言（PG 严格类型）就会报错。数值字面量本身不可能携带注入。
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "(" + ",".join(_render_value(x) for x in value) + ")"
    return _quote(value)


def _resolve_filter_op(cfg: BusinessConfig, ftype: str, value) -> Tuple[str, str]:
    """把过滤取值解析成 (SQL 算子, 已渲染的值表达式)。

    白名单规则：算子名 → SQL 记号的映射**只能**来自配置 `filter_ops[ftype]`。
    规格里给的算子名不在白名单 → 编译期拒绝（绝不把名字直接拼进 SQL）。
    为什么不能"默认放行常用算子"：`!=` 用在等值过滤上会静默改变语义
    （"运费占比"变成"非该州的运费占比"），而配置声明是**逐过滤类型**授权的最小面。
    """
    ops = (getattr(cfg, "filter_ops", None) or {}).get(ftype) or {}
    if not ops:
        # 未声明算子白名单 → 退回保守语义：只允许等值。
        # （不是"默认放行常用算子"：放行 != 会静默改变语义，而 `{op}` 模板也不存在。）
        ops = {"eq": "="}
    if isinstance(value, dict):
        name = str(value.get("op") or "eq")
        val = value.get("value")
    elif isinstance(value, (list, tuple)):
        name, val = "in", list(value)
    else:
        name, val = "eq", value

    if name not in ops:
        raise CompileError(
            f"过滤「{ftype}」不支持算子「{name}」"
            f"（已授权算子: {sorted(ops) or '仅等值'}）。"
            "如需该语义，请在语义层配置里为该过滤声明算子白名单。")

    op_sql = ops[name]
    if name == "between":
        if not (isinstance(val, (list, tuple)) and len(val) == 2):
            raise CompileError(f"过滤「{ftype}」的 between 需要恰好两个边界值")
        return op_sql, f"{_render_value(val[0])} AND {_render_value(val[1])}"
    if name in ("in", "nin"):
        if not isinstance(val, (list, tuple)) or not val:
            raise CompileError(f"过滤「{ftype}」的 {name} 需要非空取值列表")
        return op_sql, _render_value(list(val))
    if isinstance(val, (list, tuple)):
        raise CompileError(f"过滤「{ftype}」的算子「{name}」只接受单值")
    return op_sql, _render_value(val)


def render_filter(cfg: BusinessConfig, ftype: str, value) -> str:
    tmpl = cfg.filter_templates.get(ftype)
    if not tmpl:
        raise CompileError(f"未知过滤类型: {ftype}")
    if ftype == "time_range":
        start, end = resolve_time_range(value)
        return tmpl.format(start=start, end=end)
    op_sql, val_sql = _resolve_filter_op(cfg, ftype, value)
    if "{op}" in tmpl:
        return tmpl.format(op=op_sql, value=val_sql)
    # 模板没写 {op}：只允许等值/集合两种"模板本身已含运算符"的写法。
    # 其余算子若被放行，运算符会无处安放（要么被丢弃、要么被拼错），因此显式拒绝。
    if op_sql not in ("=", "IN", "NOT IN"):
        raise CompileError(
            f"过滤「{ftype}」的模板未包含 {{op}}，无法表达算子「{op_sql}」；"
            "请在配置里把模板写成 `列 {op} {value}` 形式后再使用比较/区间语义")
    return tmpl.format(value=val_sql)


def _render_having(cfg: BusinessConfig, metric_expr: str,
                   having: Sequence[Tuple[str, object]]) -> List[str]:
    """把 (算子名, 值) 渲染成 HAVING 子句（对本指标自身的聚合值做后置筛选）。

    为什么需要它：`每个国家的语言数 > 2` 这类问题的筛选条件作用在**聚合结果**上，
    放进 WHERE 是错的（SQL 里 WHERE 不能引用聚合），只能进 HAVING。
    规格原先没有 HAVING 位置，于是这类问题只能被拒答 —— 这正是"表达力不足"的一种。
    """
    if not having:
        return []
    if not re.search(r"\b(SUM|COUNT|AVG|MIN|MAX)\s*\(", metric_expr or "", re.I):
        raise CompileError("HAVING 只能用于聚合指标（本指标表达式不是聚合函数）")
    ops = getattr(cfg, "metric_ops", None) or {}
    out: List[str] = []
    for name, value in having:
        name = str(name)
        if name not in ops:
            raise CompileError(f"HAVING 不支持算子「{name}」（已授权: {sorted(ops)}）")
        op_sql = ops[name]
        if name == "between":
            if not (isinstance(value, (list, tuple)) and len(value) == 2):
                raise CompileError("HAVING 的 between 需要恰好两个边界值")
            rhs = f"{_render_value(value[0])} AND {_render_value(value[1])}"
        elif name in ("in", "nin"):
            rhs = _render_value(list(value))          # type: ignore[arg-type]
        else:
            if isinstance(value, (list, tuple)):
                raise CompileError(f"HAVING 的算子「{name}」只接受单值")
            rhs = _render_value(value)
        out.append(f"{metric_expr} {op_sql} {rhs}")
    return out



def _first_of_month(d: datetime.date) -> datetime.date:
    return d.replace(day=1)


def resolve_time_range(spec: str, now: Optional[datetime.date] = None) -> Tuple[str, str]:
    """把时间语义（本月/上月/最近N天/YYYY-MM）转成 SQL 字面量 (start, end)。

    相对时间词的基准日**不是系统当天**，而是数据基准日（config.data_asof()）——
    否则「本月 / 上月」会落在数据窗口之外（Olist 只到 2018-10），查询必然为空。
    """
    now = now or _config.data_asof()
    # 归一显式时间语义（把 LLM 可能给出的"上一期+当期"拼接串收敛成单个月份 token），
    # 否则"2018-05-01,2018-06-30"这类串会落到下面"最近30天"的静默默认分支 → 查空窗。
    s = _config.canonical_time_spec(spec)
    m = re.fullmatch(r"(\d{4})[年\-](\d{1,2})月?", s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        start = datetime.date(y, mo, 1)
        end = _first_of_month(datetime.date(y + (mo == 12), (mo % 12) + 1, 1))
        return _quote(start.isoformat()), _quote(end.isoformat())
    if "上上" in s:
        # 必须在「上月」判定之前：否则「上上个月」含子串「上个月」会被当成上个月
        fm = _first_of_month(now)
        prev1 = _first_of_month(fm - datetime.timedelta(days=1))
        prev2 = _first_of_month(prev1 - datetime.timedelta(days=1))
        return _quote(prev2.isoformat()), _quote(prev1.isoformat())
    if "上月" in s or "上个月" in s:
        fm = _first_of_month(now)
        return _quote(_first_of_month(fm - datetime.timedelta(days=1)).isoformat()), _quote(fm.isoformat())
    if "本周" in s:
        start = now - datetime.timedelta(days=now.weekday())
        return _quote(start.isoformat()), _quote((start + datetime.timedelta(days=7)).isoformat())
    if "上周" in s:
        start = now - datetime.timedelta(days=now.weekday() + 7)
        return _quote(start.isoformat()), _quote((start + datetime.timedelta(days=7)).isoformat())
    if "本月" in s or "这个月" in s:
        fm = _first_of_month(now)
        return _quote(fm.isoformat()), _quote(_first_of_month(fm + datetime.timedelta(days=31)).isoformat())
    mm = re.search(r"(\d+)\s*天", s)
    if mm:
        n = int(mm.group(1))
        return _quote((now - datetime.timedelta(days=n)).isoformat()), _quote(now.isoformat())
    # 无法识别的时间语义：**fail-closed 拒绝**，绝不静默回落到"最近30天"——
    # 否则用户问"最近一年 / 2026Q1"时，取数会悄悄查一个他根本没问的窗口，
    # 结果看起来正常、实际答非所问。
    raise CompileError(
        f"无法识别的时间语义「{spec}」：仅支持 YYYY-MM / 本月 / 上月 / 上上个月 / "
        f"最近N天 / 本周 / 上周；不做「默认最近30天」的静默兜底，请给出明确时间范围")


def dimension_sql(cfg: BusinessConfig, dim: str, time_grain: Optional[str] = None) -> str:
    """维度 -> SQL 片段。dt 维度支持按时间粒度改写。"""
    if dim == "dt" and time_grain:
        expr = TIME_GRAINS.get(time_grain)
        if not expr:
            raise CompileError(f"不支持的时间粒度: {time_grain}")
        return expr
    d = cfg.dimensions.get(dim)
    if not d:
        raise CompileError(f"未知维度: {dim}")
    return d.sql_fragment


def parse_derived(metric_key: str) -> Optional[Dict]:
    """解析派生指标语法：ratio@分子/分母 或 share@基础指标。"""
    if metric_key.startswith("ratio@"):
        body = metric_key[len("ratio@"):]
        if "/" not in body:
            raise CompileError(f"ratio 语法应为 ratio@分子/分母，收到 {metric_key}")
        a, b = body.split("/", 1)
        return {"kind": "ratio", "numerator": a.strip(), "denominator": b.strip()}
    if metric_key.startswith("share@"):
        return {"kind": "share", "base": metric_key[len("share@"):].strip()}
    return None


def _check_support(m: Metric, dim_keys: Sequence[str], filter_types: Sequence[str],
                   cfg: BusinessConfig) -> None:
    """**编译期**校验维度/过滤是否在该指标声明的支持范围内。

    历史缺陷：支持度只在 matcher 层校验，编译器一律放行。于是一旦有别的入口
    （指标编辑、派生指标、直接调用 API/脚本）绕过 matcher，就会编译出
    `cancellation_rate + category` 这种没注入 products JOIN 的 SQL：编译成功、
    执行报 "no such column: p"，甚至（如 aov+category）执行成功却给出未认证口径。
    约束必须落在编译器上，否则"认证"只是入口层的君子协定。
    """
    bad: List[str] = []
    for d in dim_keys:
        if m.support_dims and d not in m.support_dims:
            dname = cfg.dimensions[d].name if d in cfg.dimensions else d
            bad.append(f"{m.name} 不支持按「{dname}」统计")
    for ft in filter_types:
        if m.support_filters and ft not in m.support_filters:
            bad.append(f"{m.name} 不支持「{ft}」过滤")
    if bad:
        raise CompileError("；".join(bad))


def _inject(cfg: BusinessConfig, m: Metric, dim_keys: Sequence[str],
            filter_types: Sequence[str]) -> str:
    """注入 JOIN，并把 sqlgen 的注入失败翻译成编译错误（对上层是同一类拒绝）。"""
    try:
        return inject_dim_joins(cfg, m, dim_keys, filter_types)
    except JoinInjectionError as e:
        raise CompileError(str(e)) from e


def _apply_row_filters(join_sql: str, from_clause: str,
                       row_filters: Sequence[str]) -> List[str]:
    """把行级过滤谓词并入 WHERE，并**校验谓词的表确实在查询里**（否则拒绝）。

    行级过滤只能收紧权限、不能失效。谓词引用了未加入的表时（例如某指标口径里没有
    order_items），若放任不管就会生成一条"过滤条件引用未知别名"的 SQL —— 要么报错，
    要么（更糟）在别的方言里被当成字符串而静默失效，用户于是看到本不该看到的全量数据。
    """
    clauses = [c.strip() for c in (row_filters or []) if str(c).strip()]
    if not clauses:
        return []
    from .permissions import missing_row_filter_aliases
    missing = missing_row_filter_aliases(f"{from_clause} {join_sql}", clauses)
    if missing:
        raise CompileError(
            f"行级权限无法生效：过滤条件引用了查询中不存在的表别名 {missing}。"
            f"该指标的取数范围里没有这些表，为避免越权返回全量数据，本次请求被拒绝。")
    return clauses


# ---------------------------------------------------------------- 多指标 / 跨指标 HAVING

def _context_fp(cfg: BusinessConfig, m: Metric, dim_keys: Sequence[str],
                filter_types: Sequence[str]) -> Tuple[str, str, str]:
    """指标查询上下文指纹：主表 / 行级口径 / 注入后的 JOIN。

    多个指标合并进同一条 SELECT 时，只要其中一个需要额外 JOIN，合并后的 JOIN
    会把**其它**指标的行数放大（例：人口合计与语言种数同桌，后者需 countrylanguage），
    SUM(Population) 被语言条数乘一遍 —— 编译成功、执行成功、数字错。
    这类口径漂移必须拦在编译期，而不是等用户拿到错误数字。
    """
    join_sql = _inject(cfg, m, dim_keys, filter_types)
    return (m.from_clause.strip(), (m.where_core or "1=1").strip(),
            re.sub(r"\s+", " ", join_sql or "").strip().lower())


def _having_metric_expr(cfg: BusinessConfig, spec: QuerySpec, primary: Metric,
                        primary_ctx: Tuple[str, str, str]) -> str:
    """跨指标 HAVING 的表达式只能来自**已登记指标**，且不得引入主查询没有的 JOIN。

    单指标形态下 HAVING 作用于 `primary.metric_expr`；指定 `having_metric` 时改为
    作用于另一个已登记指标的 `metric_expr`（如返回总人口、按平均寿命筛组）。
    表达式永远从配置读取，规格里只出现指标 key —— 与算子白名单同一套安全模型。
    """
    if not spec.having_metric:
        return primary.metric_expr
    hm = cfg.metrics.get(spec.having_metric)
    if not hm:
        raise CompileError(
            f"未知 HAVING 指标「{spec.having_metric}」：只能填语义层已登记的指标 key，"
            "不能把任意表达式送进查询")
    h_own_join = re.sub(r"\s+", " ", _inject(cfg, hm, [], []) or "").strip().lower()
    if (hm.from_clause.strip() != primary_ctx[0]
            or (hm.where_core or "1=1").strip() != primary_ctx[1]):
        raise CompileError(
            f"HAVING 指标「{hm.key}」与主指标「{primary.key}」的主表/行级口径不同源，"
            "无法在同一查询内做组内筛选")
    if h_own_join and h_own_join != primary_ctx[2]:
        raise CompileError(
            f"HAVING 指标「{hm.key}」需要额外 JOIN，但主指标查询里没有；"
            "合并会放大主指标的聚合值，拒绝")
    return hm.metric_expr


def _compile_multi(cfg: BusinessConfig, spec: QuerySpec,
                   row_filters: Sequence[str], keys: List[str]) -> CompiledQuery:
    """多指标并列编译：一条 SELECT 返回多个**已认证**指标，共享维度/过滤/JOIN 上下文。

    输出列顺序＝指标在 `cfg.metrics` 中的**登记顺序**（确定性、与题面措辞解耦），
    后面跟维度列；`CompiledQuery.metric_exprs` 落每列的配置原式，供取数链逐列验口径。
    """
    unknown = [k for k in keys if k not in cfg.metrics]
    if unknown:
        raise CompileError(f"多指标并列含未登记指标 {unknown}：拒绝回答，不返回半个答案")
    if any(parse_derived(k) for k in keys):
        raise CompileError("多指标并列暂不支持派生指标（ratio@/share@）")
    if spec.top:
        raise CompileError("多指标并列不支持 top 取前 N（没有唯一排序口径）")

    order = [k for k in cfg.metrics if k in keys]
    ms = [cfg.metrics[k] for k in order]

    dim_keys = [d for d in (spec.dims or []) if d in cfg.dimensions]
    if len(dim_keys) != len(spec.dims or []):
        raise CompileError(
            f"未知维度: {[d for d in (spec.dims or []) if d not in cfg.dimensions]}")
    filter_types = [ft for ft, _v in (spec.filters or [])]
    ctxs = [_context_fp(cfg, m, dim_keys, filter_types) for m in ms]
    if len(set(ctxs)) > 1:
        raise CompileError(
            "多指标并列的查询上下文不同源（主表 / 行级口径 / JOIN 不一致）："
            "合并到同一条 SELECT 会让某个指标被额外 JOIN 放大，拒绝")
    for m in ms:                      # 支持度校验逐个过，任一不支持即整单拒绝
        _check_support(m, dim_keys, filter_types, cfg)

    dim_sqls = [dimension_sql(cfg, d, spec.time_grain if d == "dt" else None)
                for d in dim_keys]
    select_parts = [f"{m.metric_expr} AS {m.key}" for m in ms]
    select_parts += [f"{frag} AS {d}" for d, frag in zip(dim_keys, dim_sqls)]
    where_parts = ([ms[0].where_core]
                   if ms[0].where_core and ms[0].where_core not in ("", "1=1") else [])
    for ftype, value in (spec.filters or []):
        where_parts.append(render_filter(cfg, ftype, value))
    join_sql = _inject(cfg, ms[0], dim_keys, filter_types)
    where_parts += _apply_row_filters(join_sql, ms[0].from_clause, row_filters)
    having_expr = _having_metric_expr(cfg, spec, ms[0], ctxs[0])
    having_parts = _render_having(cfg, having_expr, spec.having or ())
    sql = _build_sql(select_parts, ms[0].from_clause, join_sql, where_parts,
                     dim_sqls, order_expr="", top=0, having_parts=having_parts)
    sources = sorted(set().union(*(set(tables_of(m)) for m in ms)))
    return CompiledQuery(
        sql=sql, metric_key=ms[0].key, metric_name="、".join(m.name for m in ms),
        metric_expr=ms[0].metric_expr, dims=dim_keys,
        filters={ft: str(v) for ft, v in (spec.filters or [])}, sources=sources,
        owner=ms[0].owner, version=ms[0].version,
        metric_keys=[m.key for m in ms],
        metric_exprs={m.key: m.metric_expr for m in ms},
    )


# 标准维度 JOIN 池：维度所需的表如果不在指标自带的 JOIN 里，就自动补上。
# 这样"支持某维度"与"能查出该维度"不会再脱节（配置声明支持 → 编译器保证可执行）。
def compile_spec(cfg: BusinessConfig, spec: QuerySpec,
                 row_filters: Sequence[str] = ()) -> CompiledQuery:
    """把 QuerySpec 确定性编译成 SQL。不合法则抛 CompileError（上层据此降级/拒绝）。

    row_filters：调用方角色的**行级过滤谓词**（RLS-lite）。注入前会校验谓词引用的别名
    确实出现在 SQL 里；引用了不存在的表 → 明确拒绝，绝不"过滤失效但照样返回全量"。
    """
    # 多指标并列 → 独立分支（单指标/老调用完全走原路径，SQL 形态不变）
    multi_keys = list(dict.fromkeys(spec.metrics or []))
    if len(multi_keys) > 1:
        return _compile_multi(cfg, spec, row_filters, multi_keys)

    derived = parse_derived(spec.metric)
    if derived:
        if spec.having:
            raise CompileError("HAVING 暂不支持派生指标（ratio/share）："
                               "其表达式是比值的组合，聚合后筛选的口径需单独登记")
        if spec.having_metric:
            raise CompileError("跨指标 HAVING 暂不支持派生指标（ratio/share）")
        return _compile_derived(cfg, spec, derived, row_filters)
    m = cfg.metrics.get(spec.metric)
    if not m:
        raise CompileError(f"未知指标: {spec.metric}")

    dim_keys = [d for d in (spec.dims or []) if d in cfg.dimensions]
    if len(dim_keys) != len(spec.dims or []):
        unknown = [d for d in (spec.dims or []) if d not in cfg.dimensions]
        raise CompileError(f"未知维度: {unknown}")

    filter_types = [ft for ft, _v in (spec.filters or [])]
    _check_support(m, dim_keys, filter_types, cfg)

    dim_sqls = [dimension_sql(cfg, d, spec.time_grain if d == "dt" else None) for d in dim_keys]
    select_parts = [f"{m.metric_expr} AS {m.key}"]
    select_parts += [f"{frag} AS {d}" for d, frag in zip(dim_keys, dim_sqls)]

    where_parts = [m.where_core] if m.where_core and m.where_core not in ("", "1=1") else []
    for ftype, value in (spec.filters or []):
        where_parts.append(render_filter(cfg, ftype, value))
    join_sql = _inject(cfg, m, dim_keys, filter_types)
    where_parts += _apply_row_filters(join_sql, m.from_clause, row_filters)
    having_expr = _having_metric_expr(
        cfg, spec, m, _context_fp(cfg, m, dim_keys, filter_types))
    having_parts = _render_having(cfg, having_expr, spec.having or ())

    sql = _build_sql(select_parts, m.from_clause, join_sql, where_parts,
                     dim_sqls, order_expr=m.metric_expr, top=spec.top,
                     having_parts=having_parts)
    return CompiledQuery(
        sql=sql, metric_key=m.key, metric_name=m.name, metric_expr=m.metric_expr,
        dims=dim_keys, filters={ft: str(v) for ft, v in (spec.filters or [])},
        sources=tables_of(m), owner=m.owner, version=m.version,
    )


def _join_alias(clause: str) -> Optional[str]:
    """取一段 JOIN 子句的别名（支持派生表 `JOIN (SELECT ...) t`）。"""
    m = re.match(r"(?:LEFT\s+|INNER\s+)?JOIN\s*", clause or "", re.I)
    if not m:
        return None
    body = clause[m.end():]
    if body.startswith("("):
        depth = 0
        for i, ch in enumerate(body):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    am = re.match(r"\s+(?:AS\s+)?([a-zA-Z_][\w]*)", body[i + 1:], re.I)
                    return am.group(1).lower() if am else None
        return None
    tm = re.match(r"([a-zA-Z_][\w]*)", body)
    if not tm:
        return None
    table = tm.group(1).lower()
    am = re.match(r"\s+(?:AS\s+)?([a-zA-Z_][\w]*)", body[tm.end():], re.I)
    if am and am.group(1).lower() not in _JOIN_STOPWORDS:
        return am.group(1).lower()
    return table


def _split_joins(text: str) -> List[str]:
    """按 JOIN 边界切出各条 JOIN 子句（深度感知，支持派生表与嵌套括号）。

    旧实现用一条正则匹配 `JOIN <表> [别名] ON ...`，遇到派生表（`JOIN (SELECT ...) r`）
    会整段匹配失败 → 子句被静默丢弃 → ratio 合并 JOIN 时丢表。
    """
    out: List[str] = []
    for m in re.finditer(r"\bJOIN\b", text or "", re.I):
        start = m.start()
        pre = re.search(r"(LEFT\s+|INNER\s+)?$", (text or "")[:start], re.I)
        if pre:
            start = pre.start()
        i, depth = m.end(), 0
        while i < len(text):
            ch = text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if depth == 0 and re.match(r"\bJOIN\b", text[i:], re.I):
                break
            i += 1
        out.append(text[start:i].strip())
    return out


def _merge_joins(*clauses: str) -> str:
    """把多段 JOIN 子句**按表别名去重**后合并。

    不能只按"子句文本"去重：两个指标可能各自写了 `oi` 的 JOIN（条件写法不同），
    文本去重会留下两条 `JOIN order_items oi`，导致 `ambiguous column name`。
    以别名为键去重才是正确的合并单位；派生表同样按别名处理。

    **同名别名但来源不同 → 明确拒绝**：例如 `avg_review` 的 `r` 是订单粒度派生表、
    `review_count` 的 `r` 是 reviews 表，合并后只能留一个，另一个指标的列会凭空消失
    （历史上表现为执行期 `no such column: r.review_id`）。这种"合并即失真"必须拦在编译期。
    """
    seen: Dict[str, str] = {}
    order: List[str] = []
    for clause in clauses:
        for part in _split_joins(clause or ""):
            alias = _join_alias(part)
            if not alias:
                continue
            prev = seen.get(alias)
            if prev is None:
                seen[alias] = part
                order.append(alias)
            elif re.sub(r"\s+", " ", prev).strip().lower() != \
                    re.sub(r"\s+", " ", part).strip().lower():
                raise CompileError(
                    f"两个指标对别名「{alias}」定义了不同的 JOIN 来源（{prev[:60]}… vs "
                    f"{part[:60]}…），无法在同一查询内合并；请改用同源指标或各自的派生定义")
    return " ".join(seen[a] for a in order)


def _MergeProxy(a: Metric, b: Metric, ja: str, jb: str):
    """把两个指标的 JOIN 合并成一个"查询上下文"（供 ratio 使用）。"""
    class _P:
        pass
    p = _P()
    p.from_clause = a.from_clause
    p.join_clause = _merge_joins(ja, jb)
    return p


def _build_sql(select_parts: Sequence[str], from_clause: str, join_clause: str,
               where_parts: Sequence[str], dim_sqls: Sequence[str],
               order_expr: str = "", top: int = 0,
               having_parts: Sequence[str] = ()) -> str:
    group_sql = ("GROUP BY " + ", ".join(dim_sqls)) if dim_sqls else ""
    having_sql = ("HAVING " + " AND ".join(having_parts)) if having_parts else ""
    order_sql = f"ORDER BY {order_expr} DESC" if (order_expr and dim_sqls) else ""
    limit_sql = f"LIMIT {int(top)}" if top else ""
    parts = [
        "SELECT " + ", ".join(select_parts),
        from_clause,
        (join_clause or "").strip(),
        ("WHERE " + " AND ".join(where_parts)) if where_parts else "",
        group_sql,
        having_sql,
        order_sql,
        limit_sql,
    ]
    return "\n".join(p for p in parts if p).strip()


def _compile_derived(cfg: BusinessConfig, spec: QuerySpec, derived: Dict,
                     row_filters: Sequence[str] = ()) -> CompiledQuery:
    """派生指标编译：ratio（两基础指标相除）与 share（占整体比例）。"""
    dim_keys = [d for d in (spec.dims or []) if d in cfg.dimensions]
    if len(dim_keys) != len(spec.dims or []):
        raise CompileError(f"未知维度: {[d for d in (spec.dims or []) if d not in cfg.dimensions]}")
    dim_sqls = [dimension_sql(cfg, d, spec.time_grain if d == "dt" else None) for d in dim_keys]
    filter_types = [ft for ft, _v in (spec.filters or [])]

    if derived["kind"] == "ratio":
        a = cfg.metrics.get(derived["numerator"])
        b = cfg.metrics.get(derived["denominator"])
        if not a or not b:
            raise CompileError(f"ratio 引用了未知指标: {derived}")
        # 支持度校验必须覆盖派生指标的两个操作数，否则"未认证组合"会从派生入口溜进来。
        _check_support(a, dim_keys, filter_types, cfg)
        _check_support(b, dim_keys, filter_types, cfg)
        # 两个基础指标必须能落在同一个查询上下文里：把两者所需的 JOIN 合并。
        if a.from_clause != b.from_clause:
            raise CompileError("ratio 的分子分母主表不同，无法在同一查询内相除")
        # 同源不仅要看主表，还要看**行级口径（where_core）**：把两个 where 直接 AND
        # 会让分子分母同时被对方的口径框住。实例：gmv 的 where 是 `status != canceled`、
        # order_count 的是 `status = delivered`，AND 之后 GMV 被悄悄改成"仅已送达"，
        # 编译成功、执行成功、数字错——正是本项目要消灭的那类口径漂移。
        if (a.where_core or "1=1").strip() != (b.where_core or "1=1").strip():
            raise CompileError(
                f"ratio 的分子分母行级口径不同（{a.key}: {a.where_core or '1=1'} / "
                f"{b.key}: {b.where_core or '1=1'}），不能直接相除")
        base = _MergeProxy(a, b, _inject(cfg, a, dim_keys, filter_types),
                           _inject(cfg, b, dim_keys, filter_types))
        key = f"{a.key}_per_{b.key}"
        expr = (f"CASE WHEN ({b.metric_expr}) IS NULL OR ({b.metric_expr}) = 0 "
                f"THEN NULL ELSE ({a.metric_expr}) * 1.0 / ({b.metric_expr}) END")
        where_parts = ([a.where_core]
                       if a.where_core and a.where_core not in ("", "1=1") else [])
        for ftype, value in (spec.filters or []):
            where_parts.append(render_filter(cfg, ftype, value))
        # 行级过滤同时作用于分子分母（同一查询上下文，两侧都收紧才不出漏）
        where_parts += _apply_row_filters(base.join_clause, a.from_clause, row_filters)
        select_parts = [f"{expr} AS {key}"] + [f"{frag} AS {d}" for d, frag in zip(dim_keys, dim_sqls)]
        sql = _build_sql(select_parts, a.from_clause, base.join_clause, where_parts,
                         dim_sqls, order_expr=expr, top=spec.top)
        return CompiledQuery(
            sql=sql, metric_key=key, metric_name=f"{a.name} / {b.name}",
            metric_expr=expr, dims=dim_keys,
            filters={ft: str(v) for ft, v in (spec.filters or [])},
            sources=sorted(set(tables_of(a)) | set(tables_of(b))),
            derived={"kind": "ratio", "numerator": a.key, "denominator": b.key,
                     "numerator_name": a.name, "denominator_name": b.name},
            owner=a.owner, version=a.version,
        )

    # share：当前分组值 / 同口径不分组的整体值（子查询保证口径一致）
    base = cfg.metrics.get(derived["base"])
    if not base:
        raise CompileError(f"share 引用了未知指标: {derived['base']}")
    if not dim_keys:
        raise CompileError("share 需要至少一个维度")
    _check_support(base, dim_keys, filter_types, cfg)
    # 主查询与分母子查询共用同一组口径过滤（where_core + spec.filters）；行级过滤另外
    # 按各自的 JOIN 上下文分别校验/追加（子查询无维度 JOIN，不能拿主查询的校验结果套）。
    base_where_parts = ([base.where_core]
                        if base.where_core and base.where_core not in ("", "1=1") else [])
    for ftype, value in (spec.filters or []):
        base_where_parts.append(render_filter(cfg, ftype, value))
    # 主查询
    rf_main_join = _inject(cfg, base, dim_keys, filter_types)
    where_parts = list(base_where_parts) + _apply_row_filters(
        rf_main_join, base.from_clause, row_filters)
    # 分母子查询是不分组的整体值：只需注入过滤条件所需的 JOIN（不能带维度 JOIN，
    # 否则分母会被维度行数放大）；过滤若引用 c./p. 而不注入就会执行期报错。
    # 行级过滤必须同时进分母子查询，否则"占比"会拿全量做分母（越权泄露总量）。
    # 注意：子查询谓词要并入**同一个** WHERE 列表，不能另拼第二个 ` WHERE ...`
    # （那会生成 `... WHERE a WHERE b` 的非法 SQL——实测所有 share@ + 行级角色都语法错）。
    sub_join = _inject(cfg, base, [], filter_types)
    sub_where_parts = list(base_where_parts) + _apply_row_filters(
        sub_join, base.from_clause, row_filters)
    sub_where_sql = (" WHERE " + " AND ".join(sub_where_parts)) if sub_where_parts else ""
    total_sub = (f"(SELECT {base.metric_expr} {base.from_clause} "
                 f"{sub_join}{sub_where_sql})")
    expr = (f"CASE WHEN {total_sub} IS NULL OR {total_sub} = 0 THEN NULL "
            f"ELSE {base.metric_expr} * 1.0 / {total_sub} END")
    key = f"{base.key}_share"
    select_parts = [f"{expr} AS {key}"] + [f"{frag} AS {d}" for d, frag in zip(dim_keys, dim_sqls)]
    sql = _build_sql(select_parts, base.from_clause,
                     _inject(cfg, base, dim_keys, filter_types), where_parts,
                     dim_sqls, order_expr=expr, top=spec.top)
    return CompiledQuery(
        sql=sql, metric_key=key, metric_name=f"{base.name}占比", metric_expr=expr,
        dims=dim_keys, filters={ft: str(v) for ft, v in (spec.filters or [])},
        sources=tables_of(base),
        derived={"kind": "share", "base": base.key, "base_name": base.name},
        owner=base.owner, version=base.version,
    )
