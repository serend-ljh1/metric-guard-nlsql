"""apiroutes.workspace：个人工作台端点（查询历史 / 收藏 / 反馈）。

为什么要有这一组端点：`storage` 里早就有 `audit_logs` / `favorites` / `feedback`
三张表与配套读写函数，但**没有任何端点**把它们暴露出来 —— 用户问过的历史只能去
查审计、收藏与反馈更是"有表无入口"。于是"查询历史 / 收藏回访 / 反馈坏例"这三件
最日常的事在系统里根本做不到。

这里把它们接上（**只增不改**：既有端点路径与响应结构不动）：
    GET    /api/history             当前调用者的查询历史（分页，来自审计权威存储）
    GET    /api/favorites           当前调用者的收藏
    POST   /api/favorites           新增收藏
    DELETE /api/favorites/{id}      删除自己的收藏（他人收藏删不掉）
    POST   /api/feedback            提交点赞/点踩 + 评论
    GET    /api/feedback            查看反馈（非 admin 只看自己的；admin 看全部）
    GET    /api/feedback/export     导出坏例为 JSONL 附件（仅 admin，待标注候选集）
    GET    /api/feedback/annotations/queue   待标注队列（仅 admin）
    POST   /api/feedback/annotations        提交人工标注 gold（仅 admin，校验登记）
    GET    /api/feedback/annotations        已标注清单（仅 admin）
    GET    /api/feedback/annotations/export 导出已标注用例（仅 admin，评测集同构）

身份一律走 `_identify`（登录会话 > 静态 token > 默认角色）：历史与收藏都以
**调用者为维度**隔离；反馈导出与标注是跨用户数据、且标注会定义评测集 gold，
因此单独要求 admin。

反馈闭环的真实形态（不夸大）：点踩 → 导出**待标注候选集** → 人工补 gold →
校验登记 → 导出评测集同构 JSONL → 离线脚本 dry-run 去重并入。系统只校验人
填的 gold 是否合法，**绝不**根据问题文本推断真值；`needs_annotation` 只出现在
待标注候选集，已标注导出里没有这个标记（否则评测集会把它当成字段名）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, Optional

from fastapi import APIRouter, Header, HTTPException, Response

from .deps import AnnotationIn, FavoriteIn, FeedbackIn, _identify, _rate_limit

router = APIRouter()


@router.get("/api/history")
def api_history(limit: int = 50, offset: int = 0,
                x_api_token: Optional[str] = Header(default=None)):
    """当前调用者的查询历史（时间倒序，分页）。

    读审计权威存储（SQLite 而非 JSONL 镜像），按 `username` 隔离：
    登录用户看到的就是"我"问过的；未配置凭据时本地默认身份为 anonymous，
    只看到本机匿名查询，不会串到别人。
    """
    ident = _identify(x_api_token, "analyst")
    from sqlpa.business import storage
    lim = max(1, min(limit, 500))
    off = max(0, offset)
    rows = storage.list_audit(username=ident["username"], limit=lim, offset=off)
    return {"username": ident["username"], "total": storage.count_audit(ident["username"]),
            "limit": lim, "offset": off, "items": rows}


@router.get("/api/favorites")
def api_favorites(x_api_token: Optional[str] = Header(default=None)):
    """当前调用者的收藏列表。"""
    ident = _identify(x_api_token, "analyst")
    from sqlpa.business import storage
    return storage.list_favorites(ident["username"])


@router.post("/api/favorites")
def api_add_favorite(body: FavoriteIn, x_api_token: Optional[str] = Header(default=None)):
    """新增一条收藏（标题必填）。"""
    ident = _identify(x_api_token, "analyst")
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="收藏标题不能为空")
    _rate_limit(ident["caller"], "favorite")
    from sqlpa.business import storage
    storage.add_favorite(ident["username"], title[:120], body.user_input or "",
                         body.generated_sql or "")
    return {"ok": True, "username": ident["username"]}


@router.delete("/api/favorites/{fav_id}")
def api_delete_favorite(fav_id: int, x_api_token: Optional[str] = Header(default=None)):
    """删除**自己的**收藏（`delete_favorite` 按 username 过滤，删不到别人的）。"""
    ident = _identify(x_api_token, "analyst")
    from sqlpa.business import storage
    if not storage.delete_favorite(int(fav_id), ident["username"]):
        raise HTTPException(status_code=404, detail=f"收藏不存在或不属于当前用户：{fav_id}")
    return {"ok": True, "id": int(fav_id)}


@router.post("/api/feedback")
def api_submit_feedback(body: FeedbackIn, x_api_token: Optional[str] = Header(default=None)):
    """提交对一次查询的反馈（rating 仅允许 1 / -1）。"""
    ident = _identify(x_api_token, "analyst")
    if body.rating not in (1, -1):
        raise HTTPException(status_code=400, detail="rating 仅允许 1（点赞）或 -1（点踩）")
    _rate_limit(ident["caller"], "feedback")
    from sqlpa.business import storage
    storage.insert_feedback(body.query_id or "", ident["username"],
                            body.user_input or "", body.generated_sql or "",
                            int(body.rating), body.comment or "")
    return {"ok": True, "rating": int(body.rating)}


@router.get("/api/feedback")
def api_list_feedback(rating: Optional[int] = None, limit: int = 100,
                      x_api_token: Optional[str] = Header(default=None)):
    """查看反馈：非 admin 只看自己的，admin 可看全部（rating=-1 即为坏例）。"""
    ident = _identify(x_api_token, "analyst")
    from sqlpa.business import storage
    rows = storage.list_feedback(rating=rating, limit=max(1, min(limit, 500)))
    if ident["role"] != "admin":
        rows = [r for r in rows if r.get("username") == ident["username"]]
    return {"rating": rating, "count": len(rows), "items": rows}


@router.get("/api/feedback/export")
def api_export_feedback(rating: Optional[int] = -1, limit: int = 500,
                        x_api_token: Optional[str] = Header(default=None)):
    """导出反馈坏例为 **JSONL 附件**（仅 admin，默认只导 rating=-1）。

    为什么是附件流而不是「写文件」：库层 `export_badcases(path)` 需要调用方给一个服务端
    本地路径；API 若直接暴露该参数，等于让请求决定服务端往哪里写文件（路径穿越 / 残留文件）。
    本端点因此**不接受任何路径参数**，只把 JSONL 作为下载响应返回，服务端不落盘。

    为什么要求 admin：`list_feedback` 是全量查询（无用户隔离），而 `/api/feedback` 对
    非 admin 只返回自己的记录。导出属于跨用户数据读取，权限必须与「能看到全部」一致。

    诚实边界：导出的是**待标注候选集**，不是可直接执行的评测集。feedback 行里没有
    `expect` / `metric` / `dims` 这类 gold，每行带 `needs_annotation=True` 与空壳
    `eval_schema_hint`；系统绝不自动推断真值——否则就是把「用户点踩」当成「已标注评测集」，
    会让回归数字失真。人工补齐 gold 后才能并入 `evaluation/business_questions.jsonl`。
    """
    ident = _identify(x_api_token, "analyst")
    if ident["role"] != "admin":
        raise HTTPException(status_code=403,
                            detail="导出反馈坏例需要 admin 权限（导出内容含跨用户反馈数据）")
    if rating not in (-1, 1):
        raise HTTPException(status_code=400, detail="rating 仅允许 -1（坏例）或 1（好评）")
    _rate_limit(ident["caller"], "feedback_export")
    from sqlpa.business import storage
    text, n = storage.badcases_as_jsonl(rating=int(rating), limit=limit)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=text,
        media_type="application/x-ndjson; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="badcases-{stamp}.jsonl"',
            "X-Badcase-Count": str(n),
            "Cache-Control": "no-store",
        },
    )


# ================= 坏例标注闭环（人工 gold，仅 admin） =================

def _admin_only(x_api_token: Optional[str]) -> Dict:
    """标注会定义评测集 gold，权限必须比「看自己的反馈」更严。"""
    ident = _identify(x_api_token, "analyst")
    if ident["role"] != "admin":
        raise HTTPException(status_code=403,
                            detail="坏例标注会定义评测集 gold，需要 admin 权限")
    return ident


@router.get("/api/feedback/annotations/queue")
def api_annotation_queue(limit: int = 200, x_api_token: Optional[str] = Header(default=None)):
    """待标注坏例（rating=-1 且尚无 gold）。"""
    _admin_only(x_api_token)
    from sqlpa.business import storage
    rows = storage.annotation_queue(limit=max(1, min(limit, 500)))
    return {"count": len(rows), "items": rows}


@router.post("/api/feedback/annotations")
def api_annotate(body: AnnotationIn, x_api_token: Optional[str] = Header(default=None)):
    """提交人工标注：expect 取值域 + metric/dims 登记校验，留审计痕。"""
    ident = _admin_only(x_api_token)
    _rate_limit(ident["caller"], "annotation")
    from sqlpa.business import storage
    from sqlpa.business.annotation import validate_gold

    gold = {"q": body.q.strip(), "expect": (body.expect or "").strip(),
            "metric": (body.metric or "").strip() or None,
            "dims": body.dims or [], "note": body.note or ""}
    errs = validate_gold(gold)
    if errs:
        raise HTTPException(status_code=400, detail="；".join(errs))
    ok = storage.upsert_annotation(
        int(body.feedback_id), gold["q"], gold["expect"], gold["metric"],
        gold["dims"], gold["note"], annotated_by=ident["username"])
    if not ok:
        raise HTTPException(status_code=404, detail=f"反馈不存在：{body.feedback_id}")

    try:
        from sqlpa.business.audit import AuditRecord, append_audit
        append_audit(AuditRecord(
            query_id=f"annotation:{body.feedback_id}",
            username=ident["username"], user_role="admin",
            user_input=gold["q"], matched_metric=gold["metric"] or "",
            is_success=True, mode="annotation", certified=True,
            reject_reason=f"人工标注 expect={gold['expect']}"))
    except Exception:  # noqa: BLE001 —— 标注本体已成功，审计失败不应吞掉请求
        pass
    return {"ok": True, "feedback_id": int(body.feedback_id),
            "expect": gold["expect"], "metric": gold["metric"]}


@router.get("/api/feedback/annotations")
def api_list_annotations(limit: int = 200, x_api_token: Optional[str] = Header(default=None)):
    """已标注坏例清单（含原反馈上下文与标注人）。"""
    _admin_only(x_api_token)
    from sqlpa.business import storage
    rows = storage.list_annotations(limit=max(1, min(limit, 500)))
    return {"count": len(rows), "items": rows}


@router.get("/api/feedback/annotations/export")
def api_export_annotations(limit: int = 500, x_api_token: Optional[str] = Header(default=None)):
    """导出人工标注用例为评测集同构 JSONL（不落盘，不接受路径参数）。

    与 `/api/feedback/export` 的区别：那个导出的是**待标注候选集**（gold 全空），
    这个导出的是**已标注结果**（q/expect/metric/dims/note），可直接喂给
    `tools/merge_annotations.py` 做 dry-run 去重并入。
    """
    ident = _admin_only(x_api_token)
    _rate_limit(ident["caller"], "annotation_export")
    from sqlpa.business import storage
    text, n = storage.annotated_as_jsonl(limit=max(1, min(limit, 500)))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=text,
        media_type="application/x-ndjson; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="annotated-{stamp}.jsonl"',
            "X-Annotation-Count": str(n),
            "Cache-Control": "no-store",
        },
    )
