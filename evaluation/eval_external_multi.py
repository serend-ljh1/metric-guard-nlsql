#!/usr/bin/env python
"""跨库外部基准评测（Spider dev 多库子集）—— 验证"换域只加 YAML、不改引擎代码"。

为什么需要：
  单库外部评测（`eval_external_bank.py` 的 world_1）已经回答"第三方语料上机制跑得通"，
  但仍只有一个域。本研究再加入 **5 个额外域**：car_1（汽车）、flight_2（民航）、
  employee_hire_evaluation（员工/门店）、tvshow（电视节目）、cre_Doc_Template_Mgt
  （文档/模板）、dog_kennels（宠物诊疗），各写一份独立语义层 YAML（指标/维度/
  过滤词表/超纲边界），**核心引擎 0 行代码改动**，用同一把尺子（gold SQL 独立
  执行结果）判分。

口径（诚实标注）：
  - 所有库均来自 **Spider dev**（公开开发集），不是官方 held-out test；
    语义层是在看过这些库的 schema/问法后编写，因此覆盖率是"**跨库开发集覆盖**"，
    不能冒充泛化准确率。
  - 与建层无关的硬指标：**覆盖内执行正确率**（由 gold SQL 结果裁定）与
    **敢答且答错 = 0**——它们不因"看过题面"而自动变好，答错仍会被抓出。
  - 两个库的拒绝原因完整保留（含 no_metric / unsupported_pattern /
    unsupported_combination / unknown_entity），避免把"没覆盖"包装成"答对"。

跑法：
    python evaluation/eval_external_multi.py
    python evaluation/eval_external_multi.py --dbs car_1,flight_2 --spider-root "D:/ds harness/spider"
    python evaluation/eval_external_multi.py --dbs car_1 --limit 20
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from evaluation.eval_external_bank import (  # noqa: E402
    _classify_refusal, _default_spider_root, _ex_match, _gold_execute,
    _group_of, _resolve_corpus, _shape, _sqlite_value_provider,
)
from sqlpa.business.metric_config import load_config  # noqa: E402
from sqlpa.business.service import answer  # noqa: E402
from sqlpa.config import ensure_utf8_console, repo_relative  # noqa: E402
from sqlpa.sandbox.sql_executor import SqlSandbox  # noqa: E402

# 跨库套件：db_id -> 独立语义层配置（每加一个域只加一行 + 一份 YAML）
SUITE: Dict[str, str] = {
    "car_1": "config/semantic_car_1.yaml",
    "flight_2": "config/semantic_flight_2.yaml",
    "employee_hire_evaluation": "config/semantic_employee_hire_evaluation.yaml",
    "tvshow": "config/semantic_tvshow.yaml",
    "cre_Doc_Template_Mgt": "config/semantic_cre_doc_template_mgt.yaml",
    "dog_kennels": "config/semantic_dog_kennels.yaml",
}


def _eval_one(db_id: str, cfg_path: Path, spider_root: Path,
              report_dir: Path, limit: int, show_wrong: int) -> dict:
    cases, db_path, corpus_info = _resolve_corpus(spider_root, db_id)
    if cases is None:
        raise FileNotFoundError(
            f"找不到 {db_id} 语料：{spider_root / 'dev.json'} 或 {ROOT / 'evaluation' / 'spider_probe'}")
    if limit:
        cases = cases[:limit]

    cfg = load_config(cfg_path, value_provider=_sqlite_value_provider(db_path))
    fv = (cfg.matcher_keywords or {}).get("filter_values") or {}
    sb = SqlSandbox(db_path)
    details: List[dict] = []
    for i, c in enumerate(cases, 1):
        gold_rows, gold_err = None, ""
        try:
            gold_rows = _gold_execute(db_path, c["query"])
        except Exception as e:                       # noqa: BLE001
            gold_err = f"{type(e).__name__}: {e}"
        r = answer(c["question"], cfg, sb, str(db_path), llm=None,
                   role="analyst", username="eval-external-multi")
        rows = r.get("rows") if r.get("ok") else None
        if r.get("ok"):
            status = "correct" if _ex_match(rows, gold_rows) else "wrong"
            tag = ""
        else:
            status = "refused"
            tag = _classify_refusal(str(r.get("reject") or ""))
        details.append({
            "idx": i, "question": c["question"], "gold_sql": c["query"],
            "shape": _shape(c["query"]), "group": _group_of(_shape(c["query"])),
            "status": status, "refusal": tag,
            "metric": r.get("metric"), "match_method": r.get("match_method"),
            "sql": r.get("sql"), "rows": rows, "gold_rows": gold_rows,
            "gold_error": gold_err, "reject": r.get("reject"),
        })
        if status != "correct":
            mark = "✗" if status == "wrong" else "·"
            print(f"  [{db_id}:{i:3d}] {mark} {status:7s} {tag:20s} {c['question'][:78]}")

    covered = [d for d in details if d["status"] in ("correct", "wrong")]
    correct = [d for d in details if d["status"] == "correct"]
    wrong = [d for d in details if d["status"] == "wrong"]
    refused = [d for d in details if d["status"] == "refused"]
    by_refusal = dict(Counter(d["refusal"] for d in refused))
    by_group: Dict[str, dict] = {}
    for d in details:
        g = by_group.setdefault(d["group"], {"total": 0, "correct": 0, "wrong": 0, "refused": 0})
        g["total"] += 1
        g[d["status"]] += 1
    n = len(details)
    summary = {
        "total": n,
        "covered": len(covered),
        "coverage_rate": round(len(covered) / n, 4) if n else None,
        "correct": len(correct),
        "wrong": len(wrong),
        "accuracy_on_covered": round(len(correct) / len(covered), 4) if covered else None,
        "refused": len(refused),
        "refusal_rate": round(len(refused) / n, 4) if n else None,
        "refusal_breakdown": by_refusal,
        "gold_exec_errors": sum(1 for d in details if d["gold_error"]),
    }
    dev_json = Path(corpus_info["corpus_file"])
    provenance = {
        "dataset": "Spider (Yale LILY) — dev split",
        "db_id": db_id,
        "corpus_source": corpus_info["source"],
        "corpus_label": corpus_info["corpus_label"],
        "corpus_file": repo_relative(dev_json),
        "dev_json_sha256": hashlib.sha256(dev_json.read_bytes()).hexdigest(),
        "db_sha256": hashlib.sha256(db_path.read_bytes()).hexdigest(),
        "config": repo_relative(cfg_path),
        "config_metrics": len(cfg.metrics),
        "filter_value_vocab": {k: len(v) for k, v in fv.items()},
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "llm": None,
    }
    print(f"\n--- {db_id}: {len(covered)}/{n} = {(summary['coverage_rate'] or 0):.1%} 覆盖 · "
          f"覆盖内正确 {len(correct)}/{len(covered) if covered else 0} = "
          f"{(summary['accuracy_on_covered'] or 0):.1%} · wrong={len(wrong)}")
    if show_wrong:
        for d in wrong[:show_wrong]:
            print(f"  ✗ [{db_id}:{d['idx']}] {d['question']}")
            print(f"      gold: {' '.join(d['gold_sql'].split())[:160]}")
            print(f"      mine: {' '.join((d['sql'] or '').split())[:160]}")
            print(f"      rows={d['rows']} gold={d['gold_rows']}")
    return {
        "config": repo_relative(cfg_path),
        "provenance": provenance,
        "summary": summary,
        "by_gold_shape": by_group,
        "details": details,
    }


def main(argv: List[str] | None = None) -> int:
    ensure_utf8_console()
    ap = argparse.ArgumentParser(description="跨库外部基准（Spider dev 多库子集）：换域只加 YAML")
    ap.add_argument("--dbs", default=",".join(SUITE.keys()),
                    help=f"逗号分隔的库列表（可选：{', '.join(SUITE)}）")
    ap.add_argument("--spider-root", default=str(_default_spider_root()),
                    help="Spider 根目录（或设 SQLPA_SPIDER_ROOT）；缺失时回退仓库内样本语料")
    ap.add_argument("--limit", type=int, default=0, help="每库只跑前 N 题（0=全量）")
    ap.add_argument("--report-dir", default=str(ROOT / "evaluation" / "reports"))
    ap.add_argument("--show-wrong", type=int, default=10)
    args = ap.parse_args(argv)

    dbs = [x.strip() for x in args.dbs.split(",") if x.strip()]
    unknown = [d for d in dbs if d not in SUITE]
    if unknown:
        print(f"未知库 {unknown}；可选：{list(SUITE)}")
        return 2
    spider_root = Path(args.spider_root)
    out_dir = Path(args.report_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    per_db: Dict[str, dict] = {}
    for db_id in dbs:
        cfg_path = ROOT / SUITE[db_id]
        per_db[db_id] = _eval_one(db_id, cfg_path, spider_root, out_dir,
                                  args.limit, args.show_wrong)

    # ---- 汇总 ----
    all_details = [(db, d) for db, r in per_db.items() for d in r["details"]]
    total = len(all_details)
    covered = [(db, d) for db, d in all_details if d["status"] in ("correct", "wrong")]
    correct = [(db, d) for db, d in all_details if d["status"] == "correct"]
    wrong = [(db, d) for db, d in all_details if d["status"] == "wrong"]
    refused = [(db, d) for db, d in all_details if d["status"] == "refused"]
    agg = {
        "n_dbs": len(dbs),
        "databases": dbs,
        "total": total,
        "covered": len(covered),
        "coverage_rate": round(len(covered) / total, 4) if total else None,
        "correct": len(correct),
        "wrong": len(wrong),
        "accuracy_on_covered": round(len(correct) / len(covered), 4) if covered else None,
        "refused": len(refused),
        "refusal_rate": round(len(refused) / total, 4) if total else None,
        "refusal_breakdown": dict(Counter(d["refusal"] for _db, d in refused)),
        "gold_exec_errors": sum(1 for _db, d in all_details if d["gold_error"]),
        "macro_coverage_rate": round(
            sum((r["summary"]["coverage_rate"] or 0) for r in per_db.values()) / len(per_db), 4)
        if per_db else None,
        "per_db": {db: r["summary"] for db, r in per_db.items()},
    }
    report = {
        "suite": "external_bank_multi",
        "desc": ("跨库外部基准（Spider dev 多库子集）：每个域独立 YAML 语义层 + 同一套评测尺子；"
                 "验证换域不改引擎代码。所有库均属公开 dev 集，覆盖率是开发集口径；"
                 "覆盖内执行正确率与敢答且答错由 gold SQL 独立执行结果裁定。"),
        "provenance": {
            "dataset": "Spider (Yale LILY) — dev split",
            "split": "dev",
            "note": ("不同于 held-out test：题面/schema 在编写语义层时可见，故覆盖率不作泛化准确率宣称；"
                     "逐库保留完整拒绝原因与逐题明细，wrong 必须为 0（出现即失败）。"),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "llm": None,
            "config_files": {db: r["config"] for db, r in per_db.items()},
        },
        "summary": agg,
        "results": per_db,
        "wrong_details": [
            {"db": db, **{k: d[k] for k in ("idx", "question", "gold_sql", "metric", "sql",
                                           "rows", "gold_rows", "reject")}}
            for db, d in wrong
        ],
    }
    out_json = out_dir / "external_bank_multi.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 72)
    print(f"跨库外部基准（Spider dev · {len(dbs)} 库 · N={total}）")
    print(f"  总体覆盖率（开发集口径）  : {agg['covered']}/{total} = "
          f"{(agg['coverage_rate'] or 0):.1%}   "
          f"(宏平均 {agg['macro_coverage_rate']:.1%})")
    print(f"  覆盖内执行正确率          : {agg['correct']}/{agg['covered']} = "
          f"{(agg['accuracy_on_covered'] or 0):.1%}")
    print(f"  ⚠ 敢答且答错 (wrong)     : {agg['wrong']}"
          + ("   ← 必须为 0" if agg["wrong"] == 0 else "   ← 有错答，必须修口径/收窄"))
    print(f"  显式拒答                  : {agg['refused']}/{total} = {agg['refusal_rate']:.1%}")
    for k, v in sorted(agg["refusal_breakdown"].items(), key=lambda x: -x[1]):
        print(f"      - {k:22s} {v}")
    print("  分库:")
    for db, s in agg["per_db"].items():
        print(f"      {db:10s} N={s['total']:3d} 覆盖={s['covered']:3d} "
              f"({(s['coverage_rate'] or 0):.1%}) 正确={s['correct']:3d} "
              f"wrong={s['wrong']} 拒答={s['refused']:3d}")
    print(f"\n产物 -> {out_json}")
    return 0 if agg["wrong"] == 0 and agg["gold_exec_errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
