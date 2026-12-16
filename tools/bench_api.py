"""API 性能基线脚本（离线、确定性路径）。

测什么：
  GET  /health        —— 健康检查（无 DB 查询，测框架/中间件开销）
  GET  /api/metrics   —— 指标清单（读语义层配置）
  POST /api/query     —— 口径内取数（确定性编译 + SQLite 执行 + 审计落盘）
  POST /api/analyze   —— 多 Agent 分析链路（归因/下钻/决策，LLM 关闭）

口径与边界（如实声明）：
  - 用 FastAPI TestClient **进程内**调用（含 ASGI 栈/中间件/审计写库），
    不含真实网络/反向代理/TLS；结果用于**同一环境下前后对比的基线**，不是生产压测；
  - 强制移除 LLM Key → 走纯确定性离线路径，数字不含 LLM 网络延迟；
  - 审计/存储隔离到临时目录，不污染 data/app.db 与 data/audit.jsonl；
  - 限速关闭（SQLPA_RATE_LIMIT_PER_MIN=0），避免 30 次/分上限干扰采样。

运行：
  .venv/Scripts/python.exe tools/bench_api.py --n 50 --n-analyze 10
  产物：evaluation/reports/performance_bench.json（并打印 Markdown 表）
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

os.environ["SQLPA_RATE_LIMIT_PER_MIN"] = "0"
if not os.environ.get("SQLPA_DB_PATH"):
    _real = ROOT / "data" / "olist" / "olist.db"
    if _real.exists():
        os.environ["SQLPA_DB_PATH"] = str(_real)


def _pct(sorted_vals: list[float], p: float) -> float:
    """最近秩百分位（nearest-rank）。"""
    if not sorted_vals:
        return 0.0
    import math
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(p / 100 * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _bench(client, method: str, path: str, body: dict | None, n: int, warmup: int):
    for _ in range(warmup):
        r = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
        if r.status_code != 200:
            raise SystemExit(f"预热失败 {method.upper()} {path} -> {r.status_code}: {r.text[:200]}")

    lat_ms: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        r = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
        dt = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            raise SystemExit(f"压测失败 {method.upper()} {path} -> {r.status_code}: {r.text[:200]}")
        lat_ms.append(dt)

    s = sorted(lat_ms)
    total_ms = sum(lat_ms)
    return {
        "endpoint": f"{method.upper()} {path}",
        "samples": n,
        "mean_ms": round(total_ms / n, 2),
        "p50_ms": round(_pct(s, 50), 2),
        "p95_ms": round(_pct(s, 95), 2),
        "p99_ms": round(_pct(s, 99), 2),
        "max_ms": round(s[-1], 2),
        "qps": round(n / (total_ms / 1000), 1) if total_ms > 0 else 0.0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="API 性能基线（TestClient 进程内，离线确定性路径）")
    ap.add_argument("--n", type=int, default=50, help="轻量端点（health/metrics/query）采样次数")
    ap.add_argument("--n-analyze", type=int, default=10, help="/api/analyze 采样次数（链路重，默认少采）")
    ap.add_argument("--warmup", type=int, default=3, help="每个端点的预热次数")
    ap.add_argument("--out", default=str(ROOT / "evaluation" / "reports" / "performance_bench.json"))
    ap.add_argument("--question", default="各个品类的GMV", help="/api/query 的口径内问题")
    ap.add_argument("--analyze-question", default="2018年6月 GMV 为什么比上月跌？",
                    help="/api/analyze 的分析问题")
    args = ap.parse_args()

    # 离线确定性：移除 LLM Key（import api 后 .env 可能已载入）
    import api  # noqa: F401
    for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        os.environ.pop(k, None)

    # 隔离持久化，避免压测污染真实 data/app.db 与审计 JSONL
    from sqlpa.business import audit, storage
    tmp = Path(tempfile.mkdtemp(prefix="sqlpa_bench_"))
    storage._DB_PATH = tmp / "app.db"
    audit._DEFAULT_LOG = tmp / "audit.jsonl"

    from fastapi.testclient import TestClient
    client = TestClient(api.app)

    rows = [
        _bench(client, "get", "/health", None, args.n, args.warmup),
        _bench(client, "get", "/api/metrics", None, args.n, args.warmup),
        _bench(client, "post", "/api/query",
               {"question": args.question, "role": "analyst"}, args.n, args.warmup),
        _bench(client, "post", "/api/analyze",
               {"question": args.analyze_question, "role": "analyst"},
               args.n_analyze, 1),
    ]

    report = {
        "suite": "api_performance_baseline",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "env": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "transport": "FastAPI TestClient (in-process, no network/proxy)",
            "llm": "disabled (deterministic offline path)",
            "rate_limit": "disabled (SQLPA_RATE_LIMIT_PER_MIN=0)",
            "db": os.environ.get("SQLPA_DB_PATH", "default(sample)"),
            "note": "进程内基线，用于同环境前后对比；不等于生产网络压测。",
        },
        "warmup": args.warmup,
        "results": rows,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("| 端点 | 样本 | 均值 ms | P50 ms | P95 ms | P99 ms | 最大 ms | QPS |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        print(f"| `{r['endpoint']}` | {r['samples']} | {r['mean_ms']} | {r['p50_ms']} | "
              f"{r['p95_ms']} | {r['p99_ms']} | {r['max_ms']} | {r['qps']} |")
    print(f"\n已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
