"""apiroutes.query：取数与交付类端点（/api/query、/api/report、/api/metrics）。"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Response

from .deps import (ReportIn, QueryIn, ROOT, _bind_asof, _cfg, _db_path, _identify,
                   _llm, _rate_limit, _resolve_role, _sandbox, answer_impl)

router = APIRouter()


@router.post("/api/query")
def api_query(q: QueryIn, x_api_token: Optional[str] = Header(default=None)):
    _bind_asof()
    # 角色只认凭据，不认请求体（修复越权：原实现直接 role=q.role）
    ident = _identify(x_api_token, q.role)
    role, username = ident["role"], ident["username"]
    _rate_limit(ident["caller"], "query")
    a = answer_impl(q.question, _cfg(), _sandbox(), _db_path(), _llm(),
                    role=role, username=username,
                    history=q.history, confirm_id=q.confirm_id)
    a["effective_role"] = role
    # 控制响应体积
    if isinstance(a.get("rows"), list):
        a["rows"] = [list(r) for r in a["rows"][:200]]
    return a


@router.post("/api/query/csv")
def api_query_csv(q: QueryIn, x_api_token: Optional[str] = Header(default=None)):
    """同步取数的 CSV **附件流**（不落盘、不接受路径参数）。

    与 `/api/query` 共用同一条取数链、同一套角色判定（角色只认凭据）；
    与 `/api/report` 的区别是不写服务端文件、不需要静态文件服务即可下载。
    口径外问题明确 400，不返回空 CSV 冒充成功。
    """
    _bind_asof()
    ident = _identify(x_api_token, q.role)
    role, username = ident["role"], ident["username"]
    _rate_limit(ident["caller"], "query_csv")
    a = answer_impl(q.question, _cfg(), _sandbox(), _db_path(), _llm(),
                    role=role, username=username,
                    history=q.history, confirm_id=q.confirm_id)
    if not a.get("ok"):
        raise HTTPException(status_code=400,
                            detail=a.get("reject") or "取数未成功，无法导出 CSV")
    from sqlpa.business.deliver import csv_text
    text = csv_text(a.get("columns") or [], a.get("rows") or [])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="query-{stamp}.csv"',
            "X-Result-Rows": str(len(a.get("rows") or [])),
            "Cache-Control": "no-store",
        },
    )


@router.post("/api/report")
def api_report(q: ReportIn, x_api_token: Optional[str] = Header(default=None)):
    """生成**可交付产物**：带口径说明的 Markdown 报告（可选同时导出 CSV）。

    为什么要有这个端点：取数只把表格显示在屏幕上还是个 demo；真实业务需要
    能贴进周报、能转发复核的产物，且必须自带口径来源（否则数字不可信）。
    """
    from sqlpa.business.deliver import export_report
    _bind_asof()
    ident = _identify(x_api_token, q.role)
    role, username = ident["role"], ident["username"]
    _rate_limit(ident["caller"], "report")
    a = answer_impl(q.question, _cfg(), _sandbox(), _db_path(), _llm(),
                    role=role, username=username,
                    history=q.history, confirm_id=q.confirm_id)
    if not a.get("ok"):
        return {"ok": False, "reject": a.get("reject", "取数未成功，无法生成报告")}
    out_dir = Path(os.environ.get("SQLPA_REPORT_DIR") or (ROOT / "data" / "reports"))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"report-{stamp}.md"
    paths = export_report(target, q.question, a, username=username,
                          also_csv=(q.fmt in ("csv", "both")))
    return {"ok": True, "path": a.get("path"), "metric": a.get("metric"),
            "report": paths.get("report"), "csv": paths.get("csv"),
            "markdown": open(paths["report"], encoding="utf-8").read()}


@router.get("/api/metrics")
def api_metrics(x_api_token: Optional[str] = Header(default=None)):
    # 配置了 SQLPA_API_TOKENS 时指标/维度定义同样是受保护资产，不能匿名读
    _resolve_role(x_api_token, "analyst")
    cfg = _cfg()
    # 字段与 MetricIn/DimensionIn 对齐：此前只回显 6 个展示字段，前端做「编辑」时
    # 无法回填 from_clause/where_core 等必填项，一保存就会把它们覆盖成默认值（口径被悄悄改坏）。
    # 这里**只增不改**补齐完整定义，老调用方仍按原字段读取，不受影响。
    return {
        "metrics": [{"key": m.key, "name": m.name, "desc": m.desc,
                     "metric_expr": m.metric_expr, "support_dims": m.support_dims,
                     "support_filters": m.support_filters,
                     "from_clause": m.from_clause, "where_core": m.where_core,
                     "join_clause": m.join_clause, "owner": m.owner,
                     "version": m.version, "additive": m.additive,
                     "weight_metric": m.weight_metric}
                    for m in cfg.metrics.values()],
        "dimensions": [{"key": d.key, "name": d.name, "sql_fragment": d.sql_fragment,
                        "labels": d.labels}
                       for d in cfg.dimensions.values()],
        "filter_templates": list(cfg.filter_templates.keys()),
        "alias": cfg.alias,
    }
