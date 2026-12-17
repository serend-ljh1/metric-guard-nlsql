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

> 本轮优化后重测（同机同脚本 `--n 30 --n-analyze 10`）：配置解析缓存（mtime+size 失效）、
> 分段显著性历史月度序列只读缓存（按库文件指纹 + SQL 文本失效）。优化前基线：
> `/api/metrics` P50 43.5ms、`/api/query` P50 1014.6ms、`/api/analyze` P50 7342.9ms。

| 端点 | 样本 | 均值 ms | P50 ms | P95 ms | P99 ms | 最大 ms | QPS |
|---|---:|---:|---:|---:|---:|---:|---:|
| `GET /health` | 30 | 2.46 | 2.48 | 2.97 | 3.14 | 3.14 | 406.9 |
| `GET /api/metrics` | 30 | 4.99 | 4.92 | 5.49 | 5.83 | 5.83 | 200.3 |
| `POST /api/query` | 30 | 895.15 | 888.72 | 925.0 | 956.02 | 956.02 | 1.1 |
| `POST /api/analyze` | 10 | 1752.1 | 1735.43 | 1851.25 | 1851.25 | 1851.25 | 0.6 |

请求样例：

- `/api/query`：`{"question": "各个品类的GMV", "role": "analyst"}`
- `/api/analyze`：`{"question": "2018年6月 GMV 为什么比上月跌？", "role": "analyst"}`

## 读数与已知瓶颈

1. **轻量端点很快**：`/health` P95 < 4ms，说明框架 + 中间件（请求 ID/访问日志）+ CORS 开销可忽略。
2. **配置读取已缓存**：`/api/metrics` 从 43.5ms 降到 4.9ms（`metric_config.load_config` 按
   `(路径, mtime_ns, size)` 缓存并返回深拷贝；改配置/指标中心保存后签名变化立即失效）。
3. **`/api/query` 约 0.9 秒**：耗时几乎全部在 Olist 全量库上的多表 JOIN + 聚合扫描
   （`gmv` 按 `category`：扫描约 11 万 `order_items` 行，实测 SQL 执行 ~0.87s，编译仅 ~0.8ms），
   属于数据量/全表聚合的固有成本；进一步优化需要预聚合汇总表（未做，保持口径即时生效）。
4. **`/api/analyze` 约 1.7 秒（热缓存）/ 冷启动首查约 3.5 秒**：显著性的历史月度序列是
   全表 GROUP BY（全量库单维 ~1.8s），现按 `(库文件指纹, SQL 文本)` 只读缓存——同库同月
   重复分析命中缓存后不再重算（7343ms → 1735ms）；改库/换库（mtime/size 变化）自动失效。
   日序列门控（~67ms/次）与维度拆解仍每次实时查询。
5. 以上为**单机进程内基线**；多 worker + 共享 SQLite（WAL）的并发吞吐未做专门压测，
   论文/答辩中不要换算成生产 QPS 承诺。
