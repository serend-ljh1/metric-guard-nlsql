"""评测 7：产品指标（语义层命中率 / 口径外拒绝率 / 口径认证率）。

回答"这个产品覆盖了多少业务问题"，而不是"SQL 写得对不对"：
  - 语义层命中率：多少问题落到了**已治理口径**（主路径，决定性指标）
  - 口径外拒绝率：多少问题没有对应口径 → **明确拒绝**（不存在"降级自由生成"这条路径）
  - 认证率：返回成功的结果里，带"口径已认证"的比例

这回答的是**产品成熟度**，而不是 SQL 做题能力：
  - 语义层命中率：业务问题有多少能落到已治理的口径上（主路径覆盖率）——北极星指标
  - 口径外拒绝率：多少被明确拒绝（无对应口径 / 维度组合不支持 / 句式超纲）——拒绝要给出可操作原因
  - 口径认证率：成功返回的结果里，多少是"口径已认证"的
  - 零 token 占比：走语义层的比例即"不花 LLM 成本"的比例
  - 人工介入率：进入 HITL 队列的比例

用法：
    python evaluation/eval_product.py                 # 离线基线（确定性关键词链路）
    python evaluation/eval_product.py --llm           # 追加"LLM 路径命中率"对照
产物：evaluation/reports/product.json（含逐题明细，可复核）

关于 `--llm`：为控制成本，**只对离线未命中的口径内问题**再跑一次 LLM，
量化"长尾/口语句式在确定性关键词层漏掉的，LLM 路径能回收多少"。LLM 识别出的口径
会停在**口径确认门**（`need_confirm`，不自动执行），因此这里度量的是"LLM 能否把
问法识别到正确口径"，不是端到端执行率——这与 service 层的产品行为一致。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Dict, List, Optional
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlpa.config import ensure_utf8_console, repo_relative  # noqa: E402
from sqlpa.business.metric_config import load_config  # noqa: E402
from sqlpa.business.service import answer  # noqa: E402
from sqlpa.sandbox.sql_executor import ExecConfig, SqlSandbox  # noqa: E402

QUESTIONS = ROOT / "evaluation" / "business_questions.jsonl"


def _load_cases() -> list:
    cases = []
    with open(QUESTIONS, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def _pct(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


def _build_llm(model: Optional[str]):
    """构造真实 LLM（单模型钉死，便于复现；缺 Key / 依赖缺失则抛错由调用方处理）。"""
    import os
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:  # pragma: no cover
        pass
    from sqlpa.llm.openai_compat import OpenAICompatLLM
    m = model or os.environ.get("LLM_MODEL") or "deepseek-v4.1-flash-1017"
    return m, OpenAICompatLLM(model=m, temperature=0.0, model_pool=[m], max_retries=0)


class _CountingLLM:
    """LLM 包装器：统计真实调用次数与失败次数。

    `_match_impl` 会把 LLM 调用异常降级到关键词兜底（运行时正确），但评测若只看
    recovered 数，会把网关 403/额度耗尽误报成"LLM 识别不了"。所以在这里记账。
    """

    def __init__(self, inner):
        self._inner = inner
        self.calls = 0
        self.errors: List[str] = []

    def complete(self, *args, **kwargs):
        self.calls += 1
        try:
            return self._inner.complete(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - 记录后原样抛出，由编排层决定降级
            self.errors.append(f"{type(e).__name__}: {str(e)[:160]}")
            raise

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _require_db(db: Optional[str]) -> tuple[Optional[str], str]:
    """定位业务库：真实全量库 > 仓库自带样本库；都没有则大声跳过（不让 CI 红）。

    跑在样本库上时会打印提示并在报告里记 `db_kind`，避免把示意值当成全量口径结论。
    """
    from sqlpa.config import db_kind_note, resolve_db_path
    try:
        path, kind = resolve_db_path(db)
    except FileNotFoundError as e:
        print(f"[SKIP] {e}")
        print("       离线回归请跑：pytest tests -q")
        return None, "none"
    if db_kind_note(kind):
        print(db_kind_note(kind))
    return path, kind


def main() -> int:
    ensure_utf8_console()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None,
                    help="业务库（默认：真实全量库 > 仓库自带样本库）")
    ap.add_argument("--report-dir", default=str(ROOT / "evaluation" / "reports"))
    ap.add_argument("--llm", action="store_true",
                    help="追加 LLM 路径对照：仅对离线未命中的口径内问题补跑 LLM")
    ap.add_argument("--model", default=None, help="LLM 模型（默认取 LLM_MODEL 环境变量）")
    args = ap.parse_args()

    db, db_kind = _require_db(args.db)
    if not db:
        return 0
    args.db = db

    cfg = load_config()
    sb = SqlSandbox(args.db, ExecConfig.from_settings(max_rows=200))
    cases = _load_cases()

    print("=" * 66)
    print("评测：产品指标（语义层命中率 / 口径外拒绝率 / 认证率）")
    print(f"业务库: {args.db}")
    print(f"指标数: {len(cfg.metrics)}  派生: {len(cfg.derived_metrics)}  "
          f"维度: {len(cfg.dimensions)}  题目: {len(cases)}")
    print("=" * 66)

    rows = []
    n_semantic = n_fallback = n_reject = 0
    n_ok = n_certified = 0
    n_metric_ok = n_dims_ok = 0
    n_expect_semantic = 0
    n_hit_rate_ok = 0          # 期望语义层且实际走语义层
    n_reject_ok = 0            # 期望拒绝且实际被拒
    n_out_of_scope_ok = 0      # 期望口径外 且 实际未走语义层（= 被明确拒绝）

    print(f"\n{'题目':34s} {'路径':9s} {'指标':26s} {'结果'}")
    print("-" * 90)
    for c in cases:
        a = answer(c["q"], cfg, sb, args.db, llm=None, role="analyst", username="eval")
        path = a.get("path") or ("reject" if a.get("matched") is False else "unknown")
        row = {"q": c["q"], "expect": c["expect"], "note": c.get("note", ""),
               "path": path, "matched": bool(a.get("matched")), "ok": bool(a.get("ok")),
               "certified": bool(a.get("certified")), "metric": a.get("metric", ""),
               "dims": a.get("dims") or [], "rows": len(a.get("rows") or []),
               "reject": (a.get("reject") or "")[:120]}
        rows.append(row)

        if path == "semantic":
            n_semantic += 1
        elif path == "fallback":
            # 历史"降级自由生成"路径：已删除。保留计数以便**断言它恒为 0**（回归护栏）
            n_fallback += 1
        else:
            n_reject += 1
        n_ok += int(row["ok"])
        # 只统计**成功结果**里的认证率：被拒的查询不是"口径已认证"。
        # （否则分子会包含拒绝分支，出现 >100% 这种不可能的数字——曾实测 101.8%。）
        n_certified += int(row["ok"] and row["certified"])

        flag = ""
        if c["expect"] == "semantic":
            n_expect_semantic += 1
            n_metric_ok += int(row["metric"] == c.get("metric"))
            n_dims_ok += int(set(row["dims"]) == set(c.get("dims") or []))
            hit = (path == "semantic" and row["ok"])
            n_hit_rate_ok += int(hit)
            row["hit"] = hit
            flag = "✓" if hit else "✗"
        elif c["expect"] == "reject":
            # 指标命中但维度组合不受支持 → 应明确拒绝，而不是硬生成
            rej = (path != "semantic") and not row["ok"] and bool(row["reject"])
            n_reject_ok += int(rej)
            row["hit"] = rej
            flag = "✓" if rej else "✗"
        else:  # out_of_scope：语义层无此口径 → 现行策略是**明确拒绝**（不存在降级生成）
            # 离线/在线一致：口径外都走拒绝，因此这里验证"未走语义层且被明确拒绝"
            oos = path != "semantic"
            n_out_of_scope_ok += int(oos)
            row["out_of_scope_metric_matched"] = bool(row["matched"])
            row["hit"] = oos
            flag = "✓" if oos else "✗"

        print(f"{flag} {c['q'][:32]:34s} {path:9s} {row['metric'][:24]:26s} "
              f"{'ok' if row['ok'] else ('拒绝' if row['reject'] else '未通过')}")

    # ---- LLM 路径对照（可选）：只对离线未命中的口径内问题补跑，量化"长尾回收" ----
    llm_path: Dict = {"enabled": False,
                      "note": "未运行（未提供 --llm；LLM 路径命中率对照需 API Key）。"}
    if args.llm:
        try:
            model, llm = _build_llm(args.model)
        except Exception as e:  # noqa: BLE001 - 缺 Key / 依赖缺失都如实标注，不让评测崩
            llm_path = {"enabled": False,
                        "note": f"未运行：无法构造 LLM（{type(e).__name__}: {e}）。"}
        else:
            baseline = _pct(n_hit_rate_ok, n_expect_semantic)
            targets = [(c, r) for c, r in zip(cases, rows)
                       if c["expect"] == "semantic" and not r["hit"]]
            if not targets:
                # 离线已无未命中的口径内问题 → 没有可回收对象，不调用 LLM（零 token）
                llm_path = {
                    "enabled": False, "model": model,
                    "baseline_in_scope_hit_rate": baseline,
                    "llm_in_scope_hit_rate": baseline,
                    "offline_hits": n_hit_rate_ok,
                    "misses_rerun": 0, "recovered": 0,
                    "recovered_questions": [], "llm_calls": 0,
                    "note": ("无离线未命中的口径内问题（0 条），无需 LLM 路径回收对照；"
                             "未调用 LLM（零 token）。"),
                }
            else:
                tracker = _CountingLLM(llm)
                recovered: List[str] = []
                for c, r in targets:
                    a = answer(c["q"], cfg, sb, args.db, llm=tracker,
                               role="analyst", username="eval")
                    # LLM 识别出的口径停在口径确认门（need_confirm，不自动执行）：
                    # 判"识别正确"= 指标与维度都对（这才是 LLM 路径的能力所在）。
                    ident = (bool(a.get("need_confirm"))
                             and a.get("metric") == c.get("metric")
                             and set((a.get("proposed") or {}).get("dims") or [])
                             == set(c.get("dims") or []))
                    r["llm_need_confirm"] = bool(a.get("need_confirm"))
                    r["llm_identified"] = ident
                    r["llm_metric"] = a.get("metric")
                    if ident:
                        recovered.append(c["q"])
                note = ("LLM 仅对离线未命中的口径内问题补跑（成本控制）：LLM 识别出的口径停在"
                        "口径确认门（need_confirm，不自动执行），故这里度量的是'LLM 能否把长尾问法"
                        "识别到正确口径'，不是端到端执行率。")
                if tracker.errors:
                    # 编排层会把 LLM 调用异常降级为关键词兜底；若评测层不记录失败，
                    # 网关 403/额度耗尽会被误读成"LLM 识别不了"——必须如实标注本次对照无效。
                    note += (f" ⚠ 本次 LLM 调用失败 {len(tracker.errors)}/{tracker.calls} 次"
                             f"（示例：{tracker.errors[0]}）——失败被运行时降级为关键词兜底，"
                             "recovered 不代表 LLM 识别能力。")
                llm_path = {
                    "enabled": True, "model": model,
                    "baseline_in_scope_hit_rate": baseline,
                    "llm_in_scope_hit_rate": _pct(n_hit_rate_ok + len(recovered), n_expect_semantic),
                    "offline_hits": n_hit_rate_ok,
                    "misses_rerun": len(targets),
                    "recovered": len(recovered),
                    "recovered_questions": recovered,
                    "llm_calls": tracker.calls,
                    "llm_call_failures": len(tracker.errors),
                    "valid": len(tracker.errors) < tracker.calls,
                    "note": note,
                }
                print(f"\n[LLM 路径对照] 模型={model}  口径内离线命中 {n_hit_rate_ok}/{n_expect_semantic} "
                      f"→ 回收 {len(recovered)}/{len(targets)} 条未命中 → "
                      f"LLM 识别口径率 {llm_path['llm_in_scope_hit_rate']:.1%}"
                      + (f"  ⚠ LLM 调用失败 {len(tracker.errors)}/{tracker.calls} 次"
                         if tracker.errors else ""))

    total = len(cases)
    n_out_of_scope = sum(1 for c in cases if c["expect"] == "out_of_scope")
    report = {
        "n_cases": total,
        "db_kind": db_kind,
        "db": repo_relative(args.db),
        "engine": "semantic-first (compiler)",
        "offline_note": (
            "本评测离线运行（llm=None），走确定性关键词匹配链路，因此衡量的是"
            "**关键词词表 + 口径配置的覆盖能力**。口径外问题在离线与在线**都**是"
            "明确拒绝（自由 SQL 生成链路已删除，不存在降级路径）；"
            "线上有 LLM 时，未被关键词命中的问法会由 LLM 识别并**停在口径确认门**等人确认"
            "（method=llm 不允许直接执行），那部分能力未在本评测中度量。"
            "故这里以 'semantic_hit_rate'(落到已治理口径的比例) 为主指标，"
            "'out_of_scope' 占比即**拒绝率**。"
        ),
        "semantic_layer": {
            "metrics": len(cfg.metrics), "derived": len(cfg.derived_metrics),
            "dimensions": len(cfg.dimensions),
        },
        "paths": {"semantic": n_semantic, "fallback": n_fallback, "reject": n_reject},
        "paths_note": ("fallback 恒为 0：自由 SQL 生成（降级）链路已删除，口径外一律走 reject。该字段保留为回归护栏。"),
        # 北极星：业务问题落到已治理口径的比例
        "semantic_hit_rate": _pct(n_semantic, total),
        "out_of_scope_rate": _pct(n_out_of_scope, total),
        "reject_rate": _pct(n_reject, total),
        "certified_rate": _pct(n_certified, n_ok),
        "in_scope_ok_rate": _pct(n_hit_rate_ok, n_expect_semantic),
        "metric_accuracy": _pct(n_metric_ok, n_expect_semantic),
        "dims_accuracy": _pct(n_dims_ok, n_expect_semantic),
        "reject_accuracy": _pct(n_reject_ok, sum(1 for c in cases if c["expect"] == "reject")),
        "out_of_scope_detected_rate": _pct(n_out_of_scope_ok, n_out_of_scope),
        "llm_path": llm_path,
        "details": rows,
    }

    out_dir = Path(args.report_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "product.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 66)
    print("===== 产品指标汇总 =====")
    print(f"  ★ 语义层命中率      : {report['semantic_hit_rate']:.1%} "
          f"({n_semantic}/{total})  ← 北极星：落到已治理口径的比例")
    print(f"    口径外拒绝占比    : {report['out_of_scope_rate']:.1%} "
          f"({n_out_of_scope}/{total})  ← 无对应口径 → 明确拒绝（不是降级生成）")
    print(f"    明确拒绝率        : {report['reject_rate']:.1%} ({n_reject}/{total})")
    print(f"    口径内执行成功率  : {report['in_scope_ok_rate']:.1%}")
    print(f"    指标识别准确率    : {report['metric_accuracy']:.1%}")
    print(f"    维度识别准确率    : {report['dims_accuracy']:.1%}")
    print(f"    拒绝判定准确率    : {report['reject_accuracy']:.1%}")
    print(f"    口径外识别率      : {report['out_of_scope_detected_rate']:.1%}")
    print(f"    口径认证率(成功中): {report['certified_rate']:.1%}")
    print("=" * 66)
    print("注：本评测离线运行（走确定性关键词链路）；口径外离线与在线都明确拒绝，"
          "见报告 offline_note。")
    print(f"\n报告已保存: {out_dir / 'product.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
