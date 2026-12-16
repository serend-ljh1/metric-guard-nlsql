#!/usr/bin/env python
"""主动异常巡检的**调度入口**（给 cron / 任务计划程序调用）。

用法：
    python tools/run_watch.py [--db data/olist/olist.db]

行为：复用 `deliver.check_subscriptions`（内部调用 attribution.analyze，与人工归因
同一套阈值 + 显著性门控），把一轮结果整批写成 storage 快照供前端「异常巡检台」读取。
不投递告警——投递仍归 `run_subscriptions.py`，两者刻意分开：巡检是"看板快照"，
订阅是"推给人"。退出码 0=完成，2=缺库/参数问题。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlpa.business import storage  # noqa: E402
from sqlpa.business.deliver import check_subscriptions  # noqa: E402
from sqlpa.business.metric_config import load_config  # noqa: E402
from sqlpa.config import ensure_utf8_console  # noqa: E402


def main() -> int:
    ensure_utf8_console()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "olist" / "olist.db"))
    args = ap.parse_args()
    if not Path(args.db).exists():
        print(f"[SKIP] 缺少业务库 {args.db}：巡检需要真实/样本数据。")
        return 0

    alerts = check_subscriptions(load_config(), sqlite3.connect(args.db))
    snap = storage.save_watch_snapshot(alerts)
    need = [a for a in alerts if a.get("status") == "alert"]
    print(f"巡检完成：{snap['item_count']} 项，告警 {snap['alert_count']} 项（快照 #{snap['id']} @ {snap['run_at']}）")
    for a in need:
        print(f"  [{a.get('metric')}] {a.get('time_spec', '')} · "
              f"{(a.get('change_pct') or 0) * 100:+.1f}% · {a.get('summary', '')[:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
