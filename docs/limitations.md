# 诚实说明（局限与边界）

> 本文件从 [README](../README.md) 拆出：把「诚实声明 / 局限与边界」集中在一处，避免 README 头重脚轻。
> 未实现项一律如实列出，不虚构为已实现。

- **LLM 触点严格限定在"控制面"**：意图识别（自然语言 → QuerySpec）、结论/归因讲解、
  以及新增的**受限规划循环**（在算子登记表里挑下一个算子 + 填参数）与**假设验证环**（提假设）。
  这三件事**全部只做判断**：LLM **永不生成 SQL、永不直连库、永不见原始行**；算术与取数仍由确定性层完成。
  规划循环有**硬上限步数**（`PLAN_MAX_STEPS=4`）、参数须过 schema 校验；假设由**确定性判官**裁决。
  **无 LLM 时逐字回落**旧线性链——规划器/假设器整块跳过，演示与 CI 行为不变。
- RouterAgent 与 MetricMatcher 是**同一次语义匹配的两次上报**，Executor/Decision 是确定性函数——
  所谓"六 Agent"是**编排**上的六个阶段，不是六个独立智能体，README 不把它当作"多智能体更强"的证据。
- **决策轨迹（L4）是纯记录**：`agent_decision` 事件（候选/选中/被拒+原因/门控判据）只进 trace 流水与重放 UI，
  **不参与任何计算、不改变行为**；因此"多了决策卡片"不等于"决策更准"。
- **归因支持环比与同比两种基期，并有统计门控（Welch z 检验）抑制假阳性**：默认**环比**（当期 vs 上一期/上月）；
  问句含「同比 / 比去年同期 / YoY」时由确定性规则切换为**同比**（去年同期窗口，`COMPARISON_YOY`），
  分析链与取数链共用同一套判定。同比对整月窗口平移一年（2/29 自动回落到 2/28），对「最近N天」按基准日平移一年；
  **未做**春节/节假日等**季节性日历归因**（同比只换基期，不剔除节假日效应）。
  已补日历口径提示（日均波动 + 天数可解释比例），但阈值 5% 与门控 α 均为经验值、未在**真实波动分布**上标定；假阳性率已用**注入式构造真值**测出
  （`evaluation/eval_alert_quality.py` 段 B：阈值-only 66.7% → 门控后 0%，召回 100%），但那是**构造分布**下的值、
  不等于真实流量上的 FP/FN。
- **分段"显著性"只在整月环比下成立**：`z = |该段 delta| ÷ 该段历史相邻月 delta 的 pstdev`，
  要求**完整自然月窗口 + 至少 3 个历史环比点**；同比（历史≈2 年但基期口径不同）、「最近N天」滚动窗口
  一律算不出可信月度尺子 → 输出 `surprise=null` 并写明原因（`surprise_note`），不猜、不硬凑。
  阈值 2.0 与最少历史 3 点是**在 307 条有效注入题上看的**（19 个月扩样口径），存在过拟合风险：因此评测同时报 z≥1.5（83.4%）
  与 z≥2.5（76.5%）两档召回（z≥2.0 为 79.5%），阈值也放进 `settings.yaml` 可调。显著性只是**第二把尺子**，
  不改变 |delta| 主排序；hist 样本很少的长尾分段（如只出现过几个月的品类）z 会偏大，属已知边界。
- **显著性层有实测的延迟代价，已加只读缓存**：每个维度要额外跑一条「当月之前全历史、
  按 (月 × 分段) 分组」的聚合 SQL（全量 Olist 库约 11.3 万 `order_items` 行，单维 ~1.6–1.8s）。
  同环境 A/B 实测（`analyze(gmv, 2018-06, dims=[state, category])`，5 次中位数）：
  **关闭 870 ms → 开启（冷）3896 ms，增量 +3026 ms（+348%）**；按维度并行后仍受 SQLite 同文件多连接
  读的 I/O 串行化限制，收益有限（`substr` 替换日期函数实测 <1%，已放弃）。
  现已加**历史月度序列只读缓存**（键 = `(库文件指纹, SQL 文本)`，换库/改库 mtime/size 变即失效）：
  同一份库、同月重复分析 **~1.7s（热）**，冷启动首查仍 ~3.5s（`docs/performance.md`）。因此：
  - 提供 `attribution.surprise_enabled`（默认 `true`）总开关，关掉即**零额外开销**且主归因结果一字不变，
    供演示/压测等延迟敏感场景回退；评测默认开启，所有已发布数字都来自开启态；
  - 未做落库的预聚合汇总表（只做了按 `(库文件指纹, SQL 文本)` 失效的历史序列**只读内存缓存**，
  不改变任何口径/排序，库文件变动即失效——`tests/test_p1_regressions.py` 有失效回归）；
  - **原验收线「单次耗时增幅 < 20%」未达成**，此处如实替换为实测数据与可回滚路径，不粉饰。


- **比率/均值类指标不做"占波动 X%"**：分段 delta 之和在该类指标上数学不成立（AOV 按州可差到 80%），
  系统会自动降级为分段对照并说明原因。要给出真正的贡献度需要 rate/mix 分解（已实现 rate/mix 量价分解，见测试）。
- **评价类指标的口径已显式化**：Olist 的 `reviews` 表有 802 个重复 `review_id`（100,000 行 / 99,173 个唯一），
  因此"评价数/好评率"采用**去重口径**（`COUNT(DISTINCT review_id)`）并在配置 `desc` 里写明；
  `avg_review` 不支持 `category` 维度（1:多 JOIN 下 AVG 无法去重，需编译器支持子查询聚合）——现已用订单粒度预聚合派生表解决。
- **数据层**：依赖真实 Olist `data/olist/olist.db`；`data/` 下产物（审计 JSONL、HITL、报告、订阅）均为运行期生成、不进版本库。
- **会话级工作记忆已实现，LangGraph 原生 Checkpointer 与 Chroma 长时语义记忆未实现**（此前笼统写「长时记忆/Checkpoint 未实现」，
  与代码不符，本轮更正）。已落地的部分：`storage.session_load/session_save` 把扁平工作记忆
  （`metric` / `time_spec` / `dims` / `last_drill` / `att_change_pct`）写入 SQLite `session_memory` 表，
  `apiroutes/deps.py::_session_memory/_session_restore/_session_persist` 支持**跨轮、后端重启、跨 worker** 恢复，
  `apiroutes/analyze.py::_session_guard` 把记忆 dict 透传给 `run_analysis`（LangGraph StateGraph 读写），
  从而支撑「那 SP 呢」式多轮下钻；写入前有字节上限压缩与 TTL 过期清理。
  **未实现的是**：LangGraph 官方 Checkpointer（中断恢复 / 时间旅行 / 断点续跑）与基于向量库的长期语义记忆。
  前者不是"顺手接上 `MemorySaver`"：编排图**编译后缓存复用**，`state["_ctx"]` 注入了
  `cfg` / `sb` / `db_path` / `llm` / `emit` 等**不可序列化对象**，接原生 checkpointer 需先设计 `_ctx` 排除方案，
  否则序列化整个 state 会直接失败、且可能破坏「一份编译图跨请求复用」的既有约定。
  `config/settings.yaml` 只保留被代码真实读取的键——需要某能力时请先实现再接配置。
- **外部库（MySQL/PostgreSQL）**：已实现语句级安全校验、会话级只读（MySQL 显式关闭 autocommit + 只读事务；
  PG 连接参数 `default_transaction_read_only=on`）与查询级超时（`MAX_EXECUTION_TIME` / `statement_timeout`），
  并有单测锁住语句序列；但**真实库连通性仍需在装有驱动与目标库的环境验证**。
  **本轮补齐注册与管理面**：`POST /api/datasources`（admin 注册，口令加密落盘、响应只回掩码）、
  `DELETE /api/datasources/{id}`（内置 SQLite 不可删）、`POST /api/datasources/test`（试连不落盘：
  MySQL/PG 复用方言层 `ping()`，SQLite 用 `mode=ro` 只读 URI，超时限制在 1~30 秒）。
  试连能探内网，因此同样 admin-only；它只证明这次参数能连上，不等于"该库适合做指标取数"。
  另外行数上限是客户端 `fetchmany` 截断（服务端仍会扫完），所以超时护栏不可省。
- **审计**：SQLite 为**权威 sink**（append-only 触发器，禁止 DELETE/UPDATE），JSONL 仅作兼容镜像；
  `/api/audit` 只读 SQLite 并支持分页（本轮前端「系统管理」页已接入分页浏览，admin 看原文、非 admin 脱敏）。
  权威写入失败会记日志与计数（`audit_write_failures()`，`/health` 可见）；
  镜像失败只影响镜像（`audit_mirror_failures()`），不再出现"两个 sink 各说各话"。
  **表述边界**：以上是**应用层 append-only + 可追溯**，**不是密码学意义上的不可篡改** —— 审计行没有哈希链、签名或外部时间戳锚定，能直接写数据库文件的 DBA 仍可绕过应用约束。论文与答辩统一写「append-only + 可追溯」；若导师要求字面意义的不可篡改，须另加 `prev_hash → sha256` 哈希链并独立做篡改检测验证，当前未做。
- **前端已在 CI 做 lint / 单测 / 构建校验**：`web/`（Vue3 + ECharts，源码已入库）由 CI 的 `web` job 执行
  `npm ci` + `npm run lint` + `npm run test` + `npm run build`；**认证已做成独立入口页**（登录 / 自助注册 /
  访客进入，进入后所有请求带 `X-API-Token`，含 SSE 流式与 Word 文件流下载；
  静态 `SQLPA_API_TOKENS` 是服务凭据，仅供脚本/CI 在请求头携带，登录页不暴露入口）。
  **查询历史 / 收藏 / 反馈已接入前端「我的工作台」页签**
  （`/api/history`、`/api/favorites`、`/api/feedback`）；**指标中心可视化增删改页面**与
  **admin 坏例导出**（`GET /api/feedback/export`）已补齐（本轮）。
  **反馈导出的诚实边界**：库层 `storage.export_badcases(path)` 仍是给离线脚本用的「写本地文件」版本；
  API 端点**不接受路径参数**、返回 JSONL 附件流不落盘，且导出的是**待标注候选集**——每行带
  `needs_annotation=True` 与空壳 `eval_schema_hint`，`expect` / `metric` / `dims` 等 gold 一律留空。
  用户点踩**不等于**已标注评测集；人工补齐 gold 后才能并入 `evaluation/business_questions.jsonl` 跑回归。
  系统不自动推断真值（否则会把主观反馈包装成客观评测集，令数字失真）。
- **标注闭环已补齐（本轮）**，但 gold 仍必须由人填：待标注队列 `GET /api/feedback/annotations/queue` →
  `POST /api/feedback/annotations`（提交 `expect` / `metric` / `dims` / `note`，后端校验 expect 取值域
  `semantic|reject|out_of_scope` 与指标/维度是否来自权威配置）→ `GET /api/feedback/annotations/export`
  导出评测集同构 JSONL → `tools/merge_annotations.py --input <file>` **默认 dry-run**，按 q 去重、写前备份，
  只有显式 `--apply` 才并入；任一条 gold 非法则**整批拒绝**、不部分写入。标注独立成表（不改原始反馈），
  每次提交写 append-only 审计痕。**系统只校验人填的 gold，不从问题文本推断真值**；人工标注仍无人替你做。
- **数据源密码**使用 XOR+Base64 **可逆编码**（密钥取自环境变量或本机生成文件，**仅旧数据解密时回退**到源码内兜底值）存储于 `data/datasources.yaml`（已 gitignore）；仍是编码而非加密，生产部署应改用密钥管理服务（KMS）。
- **用户密码**使用 **PBKDF2-HMAC-SHA256（200k 迭代）+ 每用户随机盐 + 常量时间比较**存储于本地 SQLite（`data/app.db`，已 gitignore）；
  旧格式（全局固定盐 SHA-256）在登录时透明升级。**不再预置 `admin/admin123`**——
  需要账号请显式设置 `SQLPA_BOOTSTRAP_ADMIN_USER/PASSWORD`，否则不创建任何默认账号（`create_user()` 可建）。
- **登录会话**：`POST /api/auth/login` 校验口令后签发 **随机 token**（`sessions` 表，含归属人与到期时间，默认 12h，
  `SQLPA_LOGIN_TTL` 可调），`POST /api/auth/logout` 立即撤销，`GET /api/auth/me` 返回当前身份。
  作用是让**审计与治理动作记到具体的人**，并用 per-username 的登录限速挡撞库。
  **自助注册**：`POST /api/auth/register` 与 admin 建号共用用户名/口令策略，**角色写死 analyst**
  （请求体里的 `role` 不参与，提权只能走 admin 用户管理），注册成功即签发会话；前端认证页提供入口。
  刻意不做邮箱验证 / 邀请码 / 图形验证码：毕设单实例演示足够，生产接企业 IdP 时应由 SSO 承担。
  **已补最小口令策略**：admin 经 `POST /api/users` 建号、经 `PATCH /api/users/{name}` 重置口令时，
  校验 ≥8 位且同时含字母与数字；账号可停用（保留审计归属）与删除（同时撤销全部会话）；
  禁止改/删自己与移除最后一个可用 admin。**已补登录失败锁定**：按用户名连续失败 `SQLPA_LOGIN_MAX_FAILS`
  （默认 5）次 → 锁 `SQLPA_LOGIN_LOCK_SECONDS`（默认 300 秒），成功登录清零，锁定期间即使口令正确也返回 429；
  计数为**进程内内存**（单 worker 部署足够；多 worker 各算各的，见下条边界）。
  **已补多设备会话管理**：`GET /api/auth/sessions` 列出当前用户有效会话（仅 8 位 token 指纹与时间，不回显 token 明文；
  `current` 标记本次），`DELETE /api/auth/sessions` 登出所有设备（撤销该用户名下全部会话，含本次）。
  **仍未实现**：找回口令、MFA（需外部邮件服务/企业 IdP）—— 生产应接入企业 SSO/IdP（env bootstrap 口令不受口令策略约束，
  以免破坏既有部署）。
- **API 鉴权**：`/api/query`、`/api/analyze*`、`/api/audit`、`/api/datasources` 的角色**只认凭据、不认请求体**。
  凭据有两个来源，优先级从高到低：**登录会话**（`sessions` 表）→ 静态 `SQLPA_API_TOKENS="tokenA:admin,tokenB:analyst"`；
  静态 token 定位为**服务凭据**（脚本/CI/curl 在请求头 `X-API-Token` 携带，用户名只记 token 指纹、无法归属到人），
  浏览器端用户走账号登录/注册或本地演示访客入口，登录页不暴露静态凭据输入；
  配了静态 token 后必须带 `X-API-Token`；两者都没配时（本地/演示）按最小权限角色 `SQLPA_DEFAULT_ROLE`（默认 analyst）执行，
  `/api/audit` 对非 admin 脱敏。**生产部署务必配置 token 或接入企业鉴权**。
- **部署边界（重要）**：`start_api*.bat` 与 `docker-compose.yml` 默认以**单 worker** 启动
  （compose 可用 `SQLPA_WORKERS` 覆盖，如 `SQLPA_WORKERS=2 docker compose up -d`）。
  容器镜像基于 `python:3.12-slim`、以非 root（uid/gid 10001）运行、带 `HEALTHCHECK`（探 `/health`）；
  状态目录 `/app/data`（`app.db`、报告、HITL、审计 JSONL 镜像、数据源配置）挂命名卷 `sqlpa_data` 持久化，
  重建容器不丢；样本库随镜像预置，空卷/旧卷缺样本库时由入口脚本从镜像内种子恢复；
  默认落盘路径可用 `SQLPA_APP_DB` / `SQLPA_AUDIT_LOG` 覆盖（多实例/测试隔离）。
  SQLite 连接已开 **WAL 日志模式 + busy_timeout**（`storage._conn()`，可用 `SQLPA_SQLITE_JOURNAL_MODE` /
  `SQLPA_SQLITE_BUSY_TIMEOUT_MS` 覆盖），会话记忆（`session_memory`）与限速计数（`rate_limit`）也已落 SQLite。
  因此把 `--workers` 调大、各 worker 指向**同一个 `data/app.db`** 时，并发读写可用、状态一致、单进程重启可续
  （跨进程并发写已有回归测试，见 `tests/test_sqlite_concurrency.py`）。
  但仍**不建议**靠"多机共享同一 DB 文件"横向扩容（文件锁语义在跨机场景不可靠），跨机应改用 Redis 等共享存储。
- **存储后端"可配置但仅实现 SQLite"**：`SQLPA_STORAGE_BACKEND`（默认 `sqlite`）显式声明后端；
  配置成未实现的后端（如 `postgres`）时 **`_conn()` 立即 `ValueError`**，而不是静默按 SQLite 跑
  （静默降级会把"部署配错了"掩盖成"看起来能跑"）。仓库**不提供** Postgres/Redis 实现，也不摆跑不通的
  抽象层；`GET /api/storage-info`（仅 admin）如实回报 `backend / journal_mode / busy_timeout` 供运维核对。
  另外建表 + 迁移由"每条连接一次"改为**每进程每库一次**（`_ensure_schema`）——此前一个请求会开多条连接、
  每请求重复建表，既是浪费也在并发下反复抢写锁。
- **会话记忆写入前会压缩**：`session_save` 按 `SQLPA_SESSION_MEMORY_MAX_BYTES`（默认 64KB）把记忆压到字节上限，
  超限时按"历史列表 → 辅助字段 → 只留 `metric/time_spec`"顺序确定性压缩（不调 LLM），未超限则原样写回。
  这是**防御性上界**，不是当前记忆形态已经无界：现记忆是扁平工作记忆（metric/time_spec/dims/last_drill），
  本身不会随轮数线性增长。
- **HITL SLA / 超时升级**：工单登记即带 `due_at`（`SQLPA_HITL_SLA_HOURS`，默认 24h）；`hitl.sweep()` 巡检
  「超期未闭环 → 置 escalated 并写流转历史」「临期（不足 1h 或 SLA 的 1/4）→ 催办一次」，
  幂等（同一动作不重复触发）。入口：`tools/run_hitl_sla.py`（cron/Task Scheduler）+ `POST /api/hitl/sweep`（admin）
  + `GET /api/hitl/escalations`（看板）。投递：升级/催办结果除写本地 outbox 外，会 **POST 到 `SQLPA_HITL_WEBHOOK`**
  （未配置则显式返回"未投递"，不静默成功；投递失败被捕获并记入巡检 summary，不影响巡检本身）。
  **仍无邮件/SMS 通道**（需部署侧 SMTP/短信凭据与配额），也没有优先级重排与自动改派。
- **CORS 与限速可环境变量化**：`SQLPA_CORS_ORIGINS` 配置允许来源（默认本地前端），
  `SQLPA_RATE_LIMIT_PER_MIN` 控制端点限速（<=0 关闭）；限速计数已落 SQLite（`rate_limit` 表），重启不清零。
  默认值是本地/演示友好配置，生产请显式覆盖。
- **登录失败锁定的边界**：失败计数与锁定状态保存在**进程内内存**（按用户名，含不存在的用户名，避免枚举差异）。
  单 worker 部署足够；多 worker 部署时各 worker 分别计数，锁定额度会变宽（分布式锁定需 Redis 等共享存储，当前未实现）。
- **可观测性是进程内最小集**：每个响应带 `X-Request-ID`（合法客户端值透传，否则生成 16 位 hex；含换行/超长等非法值不采信），
  并输出一行 JSON 访问日志（logger 名 `sqlpa.access`，需部署侧配置 handler 才会落盘）。
  **没有**分布式追踪（OpenTelemetry）、集中日志平台、Prometheus `/metrics` 端点或请求级错误率面板。
- **性能基线是单机进程内基线**：`tools/bench_api.py` 用 FastAPI TestClient 测 `/health`、`/api/metrics`、`/api/query`、
  `/api/analyze` 的 P50/P95/P99，强制关闭 LLM 走纯确定性路径、审计/存储隔离到临时目录，产物
  `evaluation/reports/performance_bench.json` + `docs/performance.md`。它**不是生产网络压测**：不含真实网络/反向代理/TLS，
  未测多 worker 并发吞吐与真实 LLM 延迟（LLM 逐次延迟另有 `llm_calls` 落库分位统计）。
- **依赖与静态检查的范围**：`requirements.txt` 的直接依赖已按本地 Python 3.12 实测版本用 `==` 锁定
  （无单独 lock 文件，传递依赖版本仍随解析变化）；`pyproject.toml` 启用 ruff 最小规则（`E9/F63/F7/F82`：
  语法错误、未定义名称、重复定义等），**未启用**全量风格规则与静态类型检查（mypy）。
- **行级权限是应用层实现（RLS-lite）**：谓词注入编译后的 WHERE，可见、可测、与口径一起进审计；
  该谓词同样注入**归因链的每一条查询**（analyze / drill / factorize / 分段显著性 / 日序列门控 / 规划算子），
  与取数链共用同一份角色配置；若谓词引用的表别名在该指标取数范围里不存在（无法收紧），归因 **fail-closed**
  拒答而不是返回全量——不会出现"主查询被收紧、归因拆解却查全量"的口径分裂。
  但它**不是数据库原生 RLS** —— 绕过应用直连数据库即失效。生产应叠加数据库视图/RLS 策略或独立只读账号。
- **指标血缘是表/列级静态解析**（来自 `from_clause`/`join_clause`/表达式），不是数据库字段级血缘，
  也不含上游加工链路与字段级影响分析。**字段级血缘属设计上不做**（`docs/architecture.md` 不做清单），
  不是"排期里的待办"——README 已同步为同一口径，避免把设计边界误读成 roadmap。
- **统计门控是近似检验**：Welch z 检验假设日间独立、近似正态，对强趋势/强周期数据偏保守；
  它只用来**抑制**告警（减少假阳性），不用来"证明"波动存在。`evaluation/eval_alert_quality.py` 分两段：
  段 A 报"告警量下降与成因结构"（真实数据、无真值）；段 B 用**注入式构造真值**给真 FP/FN
  （真异常=整期缩放价格/取消部分订单；真正常=缩放使日均持平、总值只剩月长差）——
  是**构造分布**下的 FP/FN，**不等于真实流量分布**，仍需谨慎外推。
- **README 评测表格与产物的一致性已机器校验**：`evaluation/check_readme_consistency.py`
  （由 `tests/test_readme_consistency.py` 纳入 CI）逐项比对 README 表格数字与 `evaluation/reports/*.json`，
  防止"重跑后数字漂移、文档停在旧值"。告警假阳性率已由**注入式构造真值**给出（见上一条），
  **非人工标注集、非真实流量标定**——真实流量上的 FP/FN 仍未测量，如实标注为**未做**，不虚构数字。
- **主动异常巡检台是轮询快照，不是流式监控**：`tools/run_watch.py` 由 cron 定时触发，
  结果整批落 `watch_snapshots`，前端只读最新一轮；两次巡检之间的新异常不会被即时发现。
  巡检复用订阅规则与 `check_subscriptions`（含显著性门控），因此没有订阅规则时快照为空。
  页面点告警只把问题带回分析台，**仍需人工确认口径**，不绕过 HITL 门禁。
- **反事实推演是线性敏感性模拟**：按归因 delta 做 `当期 + Σ delta×(比例−1)` 的线性缩放，
  不是因果反事实/干预推断；维度间交互与结构性变化不在模型内，论文不得称"因果效应"。
- **分享图卡只含摘要**：1200×675 PNG 由浏览器 Canvas 本地绘制，含问题/变化/结论/Top3 主因，
  不是完整报告；无上传、无后端调用。
- **订阅告警无邮件/SMS 通道**：需要 SMTP/短信服务凭据与配额，属部署侧配置；仓库内提供的是
  `console / file / webhook` 三种通道 + cron 调度入口（`tools/run_subscriptions.py`），**内置调度器刻意不做**。
- **归因决策层有 50 条专家自标用例**（`evaluation/eval_decisions.py`）：40 条正例 + 10 条 BORDERLINE 判断题。
  **真值由实现者自标、非独立第三方**（`annotation_protocol.second_annotator = "unavailable"`，**未做**独立第二人标注，
  故本批数字只作回归与方法论演示，不声称泛化准确率）；离线（`llm=None`）命中 40/50=80.0%，
  `llm_value` 见 `decisions_llm.json`（50 条集实跑：规则 80.0% → 接 LLM 82.0%，判断题 0/10 → 8/10，
  LLM 调用 28 次，模型 deepseek-v4.1-flash-1017；旧模型 qwen3.8-27b 曾实测 90.0% / +10pt / 15 次调用），
  门控判据存在过拟合风险，**不要把它当普适准确率**。
  **关于「独立第二标注人」：已评估并主动放弃**。引入第二标注人需要另一人独立标注全部 50 条并签署
  交叉一致性（如 Cohen's κ），本项目为单人原型、客观上拿不到该人力。这一点**不构成有效性威胁**：
  这批用例从不声称泛化准确率，只承担 (1) 回归测试（`pytest tests` 防改坏）与 (2) 方法论演示
  （展示"决策正确性可以这样量化"）两个身份；系统级准确率由**第三方 gold** 的 Spider dev 基准支撑。
  因此保持 `second_annotator = "unavailable"`、`agreement = null`，**不虚构一致性数字**，
  也不留"没人填的标注表 + 空 κ 代码"这类看似做了、实则改变不了任何结论的空壳。
  若将来确有独立标注人，回填标注后即可用 `annotation_protocol.agreement` 升级本字段。
- **外部基准均属 dev 集，不是 held-out test**：Spider `world_1`（30.8%）以及跨库 6 域试点
  `car_1` 92 / `flight_2` 80 / `employee_hire_evaluation` 38 / `tvshow` 62 / `cre_Doc_Template_Mgt` 84 /
  `dog_kennels` 82 题（合计 **77/438 = 17.6%** 开发集覆盖，分库 26.1% / 11.2% / 31.6% / 9.7% / 16.7% / 14.6%，
  宏平均 18.3%；**覆盖内 77/77 = 100%**、**敢答且答错 0**）都属于 Spider dev；语义层在看过 schema/题面后编写，
  因此覆盖率**不是泛化能力**；真正 held-out 数字需要 Spider 未公开的 test gold。
- **跨库已新增 6 个独立域，但覆盖仍有限**：每域只加一份 YAML（`semantic_car_1.yaml` / `semantic_flight_2.yaml` /
  `semantic_employee_hire_evaluation.yaml` / `semantic_tvshow.yaml` / `semantic_cre_doc_template_mgt.yaml` /
  `semantic_dog_kennels.yaml`）+ 0 行引擎代码，证明配置驱动可换域；`flight_2` 因原库航班/城市字段带前后空格、
  gold 用未去空格字面量返回 0 行（脏值边界）只覆盖 11.2%；新增 3 域按现有"单指标聚合"能力边界只收精确计数/
  均值/最值问法，投影、argmax 实体、HAVING 返回 id、集合运算与列序不符问法均拒答（覆盖 9.7%–16.7%）。
  其余 13 个 Spider dev 库、Spider train、BIRD、CSpider/DuSQL 尚未接入。
  跨库结论只能表述为"**配置驱动在多域可复用**"，不能表述为"通用自然语言查询的高准确率"。
- **语义层表达力的剩余边界**：`QuerySpec` 现有 `{指标(可并列多个，须同源) + 维度 +
  过滤(等值/比较/区间/集合) + 组内筛选(可跨指标) + 派生(ratio/share)}`，
  仍表达不了 **INTERSECT/UNION/EXCEPT 返回实体名、子查询比较（"大于任何亚洲国家"）、
  任意列投影 / argmax（取最大者返回实体名）**。遇到这些句式系统**显式拒答**，
  而不是"猜一个"。其中"投影/argmax"是**有意不做**：那会把系统变成通用查询构建器并稀释口径治理这条主线。
  多度量与跨指标 HAVING 已于 A2 支持（world_1 覆盖率 25.0% → 30.8%，**零新增错答**）。
- **语义层表达力的剩余边界**：`QuerySpec` 现有 `{指标(可并列多个，须同源) + 维度 +
  过滤(等值/比较/区间/集合) + 组内筛选(可跨指标) + 派生(ratio/share)}`，
  仍表达不了 **INTERSECT/UNION/EXCEPT 返回实体名、子查询比较（"大于任何亚洲国家"）、
  任意列投影 / argmax（取最大者返回实体名）**。遇到这些句式系统**显式拒答**（83/120 条拒答属此类），
  而不是"猜一个"。其中"投影/argmax"是**有意不做**：那会把系统变成通用查询构建器并稀释口径治理这条主线。
  多度量与跨指标 HAVING 已于 A2 支持（覆盖率 25.0% → 30.8%，**零新增错答**）；
  目标形态覆盖率 62.5% 的剩余缺口主要来自上述有意不做的形态。
- **A3（drill 命中率）已论证无需再改**：与 A1 的 analyze 56.7% 同源，扩样后 drill **49.5%（47/95）** 同样是
  **「注入支配率」而非引擎错误率**——评测侧独立真值表与引擎 delta 表**逐题一致（95/95）**，
  且"注入靶点确已成为真值第一"的 47 题引擎**全中 (100%)**；未到 top-1 的 48 题是「90% 注入档仍被
  自然波动占走第一」的**构造难度**（或靶点上月无销售→砍后仍为正 delta）。A1 已给 drill 补上路径内显著性标注
  （扩样口径召回 61.1%，58/95；z≥1.5 64.2%、z≥2.5 54.7%），
  `abnormal_drivers` 在不改主排序的前提下指出异常段。因此**不改排序算法、不改判分尺子**
  （那等于改尺子充成绩），只把口径与 analyze 统一为「引擎保真度 vs 注入支配率」两个并列口径。
- **A2 的列序契约与诚实边界**：多指标结果列按指标**配置登记顺序**确定性输出，与题面措辞解耦；
  Spider gold 的列顺序由标注者书写习惯决定，本语料上恰与登记顺序一致，**属观察、不构成泛化保证**；
  题面并列顺序与登记顺序冲突时（29/30）**fail-closed 拒答**，判分尺子 `_ex_match` 一字未改。
  109/110 的 gold 自身有大小写 bug（`"north america"` vs 库值 `North America`，执行返回空集），
  系统按登记取值域规范化后语义正确但行集不符，**不复刻该 bug、不计入覆盖**。
  57/58 的 gold 只返回语言名一列，语义层必然返回「聚合值 + 维度」两列，属「任意列投影」边界，不覆盖。
  A2 的 4 条跨指标 HAVING 映射与 2 条词表登记属**语料驱动的域配置补齐**（开发集上看过题面），
  与通用算子分开计数；逐题见 `external_bank_world_1.json` 的 `a2_comparison.newly_covered`
  （基线 `external_bank_world_1.baseline.json` 可复跑核对）。
- **归因对照有两条口径，必须分开引用**：旧 `--mode table` 把评测侧**已聚合好的逐段表**喂给 LLM，
  任务退化成"减法 + argmax"，两臂必然高度一致——这只证明**单步算术等价**，不能当作"引擎优于/劣于 LLM"的证据。
  主结论使用 `--mode e2e`（只给问题 + schema + 口径文字，LLM 自己写 SQL，评测侧执行后再判分），
  并同时报**配对 McNemar 与 bootstrap 95% CI**。**当前产物已与扩样后题池对齐**（380 注入 / 307 有效，
  71 层全量 `--limit 0`，模型 deepseek-v4.1-flash-1017，307 次真实调用，4 并发约 14.5 分钟）：
  LLM SQL **可执行 307/307、口径正确 307/307**，两臂各 **174/307 = 56.7%**、逐题一致 **307/307**，
  McNemar 不一致格 **b=c=0 → p=1.000**，配对 bootstrap 95% CI **[0.0%, 0.0%]**，
  单臂 Wilson 区间 **[51.1%, 62.1%]**。因此结论是"**无差异**"（不是"引擎更准"）：
  引擎的价值在**可复现 / 零 token / 永不弃权 / 可追溯**。该对照为单模型单次运行，模型换代或 prompt
  改动后需重测（旧模型 qwen3.8-27b 在旧 28 题口径下也曾 15/28 对 15/28，已被本轮 307 题结果替代）。
- **外部基准只跑了确定性路径**（`llm=None`）：线上有 LLM 时的意图识别质量未在该评测中度量
  （LLM 路径另有口径确认门兜底）。
- **外部对抗语料是"按类别构造"而非官方语料文件**：99 条覆盖了已知类别（含 Oracle/MSSQL/PG/MySQL 跨方言），不等于穷举；
  策略层已由关键字黑名单改为词法级 token 检查，只读误杀率由 4.3%（1/23）降至 0.0%（0/23），但它仍是静态文本策略而非完整 SQL 解析；跨方言沙箱的执行层等价性也未在真实 MySQL/PG 上验证
  （策略层 `_sanitize` 是方言无关的，跨库安全策略不失效这一点已由语料断言）。
