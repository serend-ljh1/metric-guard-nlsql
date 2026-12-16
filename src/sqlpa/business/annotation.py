"""
sqlpa.business.annotation
=========================
坏例标注的 **gold 合法性校验**，供 API 与离线脚本共用。

用户点踩只说明「这条回答不好」，不说明正确答案是什么。本模块**只校验人工填写
后的 gold 是否合法**（expect 取值域、metric/dims 是否来自权威配置），绝不根据
问题文本推断真值 —— 那会把主观反馈包装成客观评测集，令回归数字失真。

校验用的指标/维度来自 `business_config.yaml`（指标中心的同一份权威配置），
因此「页面能填的」与「评测集能用的」是同一个口径，不会出现两套登记。
"""
from __future__ import annotations

from typing import Dict, List, Set, Tuple

# 与 evaluation/business_questions.jsonl 已在用的 expect 取值域保持一致。
EXPECTS = ("semantic", "reject", "out_of_scope")
_DERIVED_PREFIXES = ("ratio@", "share@")


def registered() -> Tuple[Set[str], Set[str]]:
    """返回权威配置中已登记的 (指标 key 集合, 维度 key 集合)。"""
    from sqlpa.business import metric_store
    data = metric_store.load_raw()
    metrics = {str(m.get("key")) for m in data.get("metrics", []) if m.get("key")}
    dims = {str(d.get("key")) for d in data.get("dimensions", []) if d.get("key")}
    return metrics, dims


def metric_is_registered(metric: str, metrics: Set[str]) -> bool:
    """已登记指标，或由已登记指标构成的派生形式（ratio@A/B、share@A）。"""
    if not metric:
        return True
    if metric in metrics:
        return True
    for prefix in _DERIVED_PREFIXES:
        if metric.startswith(prefix):
            parts = metric[len(prefix):].split("/")
            return bool(parts) and all(p in metrics for p in parts)
    return False


def validate_gold(gold: Dict) -> List[str]:
    """校验一条人工标注，返回错误列表（空列表 = 合法）。

    `expect=semantic` 必须有已登记的 metric；`reject` / `out_of_scope` 可留空
    （允许带 metric 作为「本应命中哪个指标」的说明，与现有评测集一致）。
    dims 若提供则必须全部是已登记维度，杜绝标一个配置里根本不存在的维度。
    """
    errs: List[str] = []
    if not str(gold.get("q") or "").strip():
        errs.append("q（问题原文）不能为空")

    expect = str(gold.get("expect") or "").strip()
    if expect not in EXPECTS:
        errs.append(f"expect 必须是 {' / '.join(EXPECTS)} 之一，实际为「{expect or '空'}」")

    metric = str(gold.get("metric") or "").strip()
    if expect == "semantic" and not metric:
        errs.append("expect=semantic 时必须填写已登记的指标 key")

    metrics, dims = registered()
    if metric and not metric_is_registered(metric, metrics):
        errs.append(f"指标「{metric}」未在权威配置中登记")

    got_dims = gold.get("dims") or []
    if not isinstance(got_dims, list):
        errs.append("dims 必须是列表（如 [\"state\", \"category\"]）")
    else:
        bad = [str(d) for d in got_dims if str(d) not in dims]
        if bad:
            errs.append(f"维度「{', '.join(bad)}」未在权威配置中登记")

    note = str(gold.get("note") or "")
    if len(note) > 500:
        errs.append("note 不能超过 500 字")
    return errs
