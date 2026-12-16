# 性能基线（API 进程内）

> 脚本：`tools/bench_api.py` ｜ 机器产物：`evaluation/reports/performance_bench.json` ｜
> 运行：`.venv/Scripts/python.exe tools/bench_api.py --n 30 --n-analyze 10`

## 口径（先是边界，再看数字）

- **测法**：FastAPI `TestClient` **进程内**调用（含 ASGI 路由/中间件/审计落盘/SQLite 执行），
  不经过真实网络、反向代理与 TLS，也不是多机压测。
- **用途**：同一台机器上的**前后对比基线**（回归性能、改队列/索引/缓存时对照），**不是生产吞吐承诺**。
- **LLM 关闭**：脚本移除 `LLM_API_KEY` 等环境变量，走纯确定性离线路径 —— 数字**不含 LLM 网络延迟**。
- **存储隔离**：审计/应用库指向系统临时目录，不污染 `data/app.db` 与真实审计日志。
- **限速关闭**：`SQLPA_RATE_LIMIT_PER_MIN=0`（否则 30 次/分上限会干扰采样）。
- **数据**：真实 Olist 全量库 `data/olist/olist.db`（约 66MB）。

## 基线（2026-12-16，Windows / Python 3.12.6 / 单进程）

| 端点 | 样本 | 均值 ms | P50 ms | P95 ms | P99 ms | 最大 ms | QPS |
|---|---:|---:|---:|---:|---:|---:|---:|
| `GET /health` | 30 | 3.61 | 3.62 | 3.97 | 4.14 | 4.14 | 277.1 |
| `GET /api/metrics` | 30 | 46.14 | 43.49 | 61.77 | 61.86 | 61.86 | 21.7 |
| `POST /api/query` | 30 | 1159.54 | 1014.55 | 1521.37 | 1584.51 | 1584.51 | 0.9 |
| `POST /api/analyze` | 10 | 7366.40 | 7342.94 | 7498.91 | 7498.91 | 7498.91 | 0.1 |

请求样例：

- `/api/query`：`{"question": "各个品类的GMV", "role": "analyst"}`
- `/api/analyze`：`{"question": "2018年6月 GMV 为什么比上月跌？", "role": "analyst"}`

## 读数与已知瓶颈

1. **轻量端点很快**：`/health` P95 < 4ms，说明框架 + 中间件（请求 ID/访问日志）+ CORS 开销可忽略。
2. **配置读取有固定成本**：`/api/metrics` 每次约 46ms（语义层 YAML 解析与装载），属于后续可加缓存的对象
   （目前没有做进程内缓存，换来的是改了配置文件后立即生效、无脏缓存风险）。
3. **`/api/query` 约 1 秒**：耗时主要在确定性编译 + 对 Olist 全量库的执行（多表 JOIN + 聚合），
   不含 LLM。若后续要优化，优先看 SQL 执行计划 / 预聚合（`docs/limitations.md` 已声明当前未做预聚合缓存表）。
4. **`/api/analyze` 约 7 秒**：六 Agent 编排下的多步查询（当期/上期 + 多维归因 + 下钻 + 决策），
   耗时随查询次数线性叠加；同样是纯确定性路径（无 LLM 调用）。
5. 以上为**单机进程内基线**；多 worker + 共享 SQLite（WAL）的并发吞吐未做专门压测，
   论文/答辩中不要换算成生产 QPS 承诺。
