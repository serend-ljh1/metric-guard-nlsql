# 多 Agent 协作数据分析系统（语义层优先 · 归因下钻 · 决策闭环）

> 面向**业务人员**的**多智能体协作数据分析系统**：问一句「为什么」，系统像一支分析团队那样分工协作——
> **归因往下钻到底，输出「诊断结论 + 依据 + 建议动作」，并由决策 Agent 决定该不该告警、推给谁、写进 HITL 工单**。
>
> 底座是**配置化的业务语义层**（口径由代码确定性编译、可追溯、零 token）；**口径外的问题一律明确拒绝，
> 不做自由 SQL 生成**——生成链路不放 LLM 是本项目的架构红线；
> 两侧接治理面（口径冲突检测、异常归因与逐层下钻、会话级 Agent 记忆、HITL 决策闭环、报告导出）。
> 前端为 **Vue3 + ECharts**，全链路 **SSE 流式**把每个 Agent 的思考逐步推给用户，配炫的归因可视化（驱动瀑布/下钻树/因子占比）。
>
> **主交互**：取数只是入口，**归因逐层下钻（为什么跌 → 拆 → 再拆）+ 决策收口才是主戏**——「取数→归因→诊断→决策→HITL」构成一条完整分析链。

**它解决的不是"教业务写 SQL"**，而是两件真实的事：

1. **同一个指标，不同人算出不同口径** → 指标公式写在配置里、由编译器确定性生成 SQL，并标注负责人/版本；
2. **"这个数为什么涨跌、该不该告警、推给谁"** → 归因逐层下钻定位主因，异常自动带负责人进 HITL 闭环，并可导出带口径的报告。

分三层：

- **语义层（主路径）**：27 个配置化指标 + 5 个维度（dt 支持日/周/月/季）+ 3 个派生指标（比率/占比），
  含客户生命周期价值（LTV）、复购率、复购周期等客户增长口径；指标与维度关键词统一维护在业务配置
  `matcher_keywords` 中，不再硬编码在匹配器里。
  命中即由 `compiler.py` **确定性编译** SQL——LLM 不在生成路径上，故可审计、零口径漂移、零 token。
- **LangGraph 六 Agent 分析编排**：命中口径且圈定时间范围的问题，由 **StateGraph** 编排
  RouterAgent→ExecutorAgent→AttributionAgent→ConclusionAgent→DecisionAgent（条件边分流 + 归因下钻/因子分解），
  回答问题"为什么涨跌、要不要告警、推给谁"；口径未命中则明确拒绝并给出可操作原因（不做自由 SQL 生成）。
- **治理与交付**：口径冲突检测、指标口径解释（负责人/版本）、异常归因 + **多轮下钻**、
  HITL 闭环（带负责人与 AI 归因草稿）、**报告/CSV 导出**、订阅告警。

> **实现状态（诚实声明）**：语义层优先已落地（`path=semantic`）并在**外部公开基准**上量化覆盖率；
> `langgraph` 为真实依赖（非回退路径）；本项目**不做自由 SQL 生成**——
> 其失败模式（口径漂移、无法审计、错误伪装成合理数字）不可接受，因此口径外一律明确拒绝；
> **会话级工作记忆已落地**（`session_memory` 表 + 跨轮/跨重启/跨 worker 恢复，支撑「那 SP 呢」式多轮下钻）；
> **LangGraph 原生 Checkpointer（中断恢复/时间旅行）与 Chroma 长时语义记忆未实现** —— 两者与「图编译后跨请求复用」
> 的既有约定存在冲突，未做，见 `docs/limitations.md`。
> 公式防篡改采用**结果列结构绑定**（改系数/诱饵列/注释藏表达式均被拦截）。
> **本轮补齐管理面**：坏例「人工标注 → 登记校验 → 导出 → 离线 dry-run 并入」闭环、数据源注册/试连、
> 用户管理、系统管理页（含审计浏览与存储事实）、同步取数与 CSV 附件流（详见下表）。
> 未实现项不在此虚构为已实现。

---

## 运行效果（实拍截图）

> 以下均为**真实 Olist 全量库**上跑出来的实拍图（`tools` 无参与），且**关闭 LLM**——
> 结论、归因、图表、SQL 全部来自确定性规则链路，可复现。
> 截图为 **v2 界面**（默认「纸墨」暖纸浅色主题；顶栏可一键切「曜石」深色，ECharts 与分享图卡同步换肤）。

**① 提问入口**：一句自然语言，下面给出四个可直接点的演示问题（含定向追问「主要出在哪个州？」）。

![提问入口](docs/screenshots/01_landing.png)

**② Agent 执行流水（SSE 流式）**：每个环节的意图、判断与中间产物逐步推到前端，不是等一个黑盒结果。

![Agent 执行流水](docs/screenshots/02_agent_stream.png)

**③ 完整结果页**：诊断结论 + 依据（量值可核验）+ 建议动作 + 四张归因图 + 数据溯源 + 决策收口。

![完整结果页](docs/screenshots/03_result.png)

**④ 归因可视化四图**：驱动瀑布 / 主因贡献 / 因子占比 / 下钻定位链；本次没产出的图会写明**为什么没有**。

![归因可视化](docs/screenshots/05_charts.png)

**⑤ 数据溯源**：用到的表、口径公式、过滤条件、实际执行的 SQL 全部摊开——用户不必把系统当黑盒。

![数据溯源](docs/screenshots/04_lineage.png)

**⑥ 定向维度值追问**（「主要出在哪个州？」）：跳过告警评估，直接给主因定位（州 + 品类）。

![定向追问](docs/screenshots/06_directed.png)

---

## 核心特性

**一句话概括**：
> 语义层优先的**多 Agent 协作数据分析系统**：**27 个配置化指标 + 派生指标**由编译器确定性生成 SQL（口径可追溯到负责人/版本），
> 带时间范围的波动问题交给 **LangGraph 六 Agent 分析编排**（路由→执行→归因下钻→结论→决策）；
> 在此之上提供**口径冲突检测、异常归因与多轮下钻、会话级 Agent 记忆、权限/掩码/审计、HITL 决策闭环、
> 报告与 CSV 导出、订阅告警**。所有关键结论都有可复核的离线评测（含**注入式真因的归因命中率评测**）。

**外部可比性（不是自编题的自我评价）**：
> - **Spider dev `world_1`（第三方问题 + 第三方 gold SQL，N=120）**：覆盖率（**开发集口径**） **37/120 = 30.8%**
>   （语义层目标形态"单聚合"上 **30/48 = 62.5%**）、**覆盖内执行正确率 37/37 = 100%**、**敢答且答错 0 条**。
>   换域只改 1 个 YAML（`config/semantic_world.yaml`）、**0 行业务代码**。
>   语义层表达力覆盖**集合 / 比较 / 区间 / HAVING / 否定反连接 / 多指标并列 / 跨指标 HAVING**，
>   **算子与指标表达式只出配置白名单**（新表达式一律 fail-closed）。
>   ⚠️ world_1 属 dev 集，建层时看过题面 → 30.8% 是**开发集覆盖率，不是泛化指标**；覆盖内正确率不受影响。详见
>   [`evaluation/reports/external_bank_world_1.md`](evaluation/reports/external_bank_world_1.md)。
> - **Spider dev 跨库试点（另 6 个完全不同的域：car_1 汽车 / flight_2 民航 / employee_hire_evaluation 人力门店 /
>   tvshow 电视节目 / cre_Doc_Template_Mgt 文档模板 / dog_kennels 宠物诊疗）**：
>   438 题中覆盖 77（**17.6%** 开发集覆盖，宏平均 18.3%）、覆盖内执行正确率 **77/77 = 100%**、**敢答且答错 0**；
>   每域一份独立 YAML（`config/semantic_car_1.yaml` / `semantic_flight_2.yaml` /
>   `semantic_employee_hire_evaluation.yaml` / `semantic_tvshow.yaml` /
>   `semantic_cre_doc_template_mgt.yaml` / `semantic_dog_kennels.yaml`），**核心引擎 0 行代码改动**。
>   详见 [`evaluation/reports/external_bank_multi.json`](evaluation/reports/external_bank_multi.json)。
>   ⚠️ 同样属 Spider **dev** 集（非 held-out test）；`flight_2` 覆盖率低（11.2%）源于原库机场/城市字段带前后空格、
>   gold 用未去空格字面量返回 0 行的脏数据边界，该域收窄到 clean 的航司/航班计数；其余域只覆盖能被现有语义层
>   单指标聚合精确表达且与 gold 列序/结果一致的问法，投影/argmax/集合运算显式拒答。
> - **外部对抗语料（99 条）**：危险语料拦截 **76/76 = 100%**（含 Oracle/MSSQL/PostgreSQL/MySQL
>   跨方言类别与编码/篡改绕过）、库 sha256 与行数**一字未变**，
>   另度量**只读误杀率 0/23 = 0.0%**：策略层已改为词法级 token 检查，字面量与注释里的高危词不再误杀（已固定在测试里）。
>   详见 [`evaluation/reports/sandbox_external.md`](evaluation/reports/sandbox_external.md)。

### 分析主角：六 Agent 协作编排（`src/sqlpa/analysis/orchestrator.py`）

这是把产品"主角"升级的关键——不再只是"生成一个数字"，而是**答完"为什么"并决定"怎么办"**：

| Agent | 职责 | 智能成色 |
|---|---|---|
| RouterAgent | 意图分流：取数 vs 波动归因 | LLM + 规则 |
| MetricMatcher | 定位指标/维度/时间范围（口径来自配置） | LLM + 关键词兜底 |
| ExecutorAgent | 编译 SQL → 只读沙箱取数（口径已认证） | 确定性 |
| AttributionAgent | analyze → decide_drill → factorize/drill 归因算术 | 确定性算数 + LLM 决策下一步 |
| ConclusionAgent | 把归因链翻成人话「诊断结论 + 依据 + 建议动作」 | LLM |
| DecisionAgent | 是否告警 → 推负责人 → 写 HITL 工单（带 AI 归因草稿） | 确定性 |

- **会话级 Agent 记忆**：每轮把主因建议写回一份工作记忆；下一轮「那 SP 呢？」这类省略式追问，靠记忆补全口径并沿上轮主因续钻（无需向量库，几个字段的 dict 足够）。同一 `(调用者, session_id)` 的并发分析被**串行化保护**，防止共享工作记忆被写撕裂。
- **口径待确认（HITL 前置，可信闭环）**：链路铁律是「**确定性保底、LLM 兜底、越界即拒绝**」。指标公式/维度/过滤全部取自配置；SQL 由编译器**确定性编译**，LLM 不碰 SQL。LLM 只做两件**兜底**：识别口径（从**已登记**的官方口径里选，不能即兴造新指标）、把归因翻成人话。当 MetricMatcher 用 LLM 推断口径（`method=llm`）而非确定性关键词命中时，**先停在确认门**：回显系统猜的口径 + 官方候选清单，等你确认/改选后才拉数并归因；而关键词命中、已确认、追问续钻都是确定性锁定，直接放行。
- **SSE 流式**：`/api/analyze/stream` 把 6 个 Agent 的 start/step/done 一个事件一个事件推给前端，逐卡片渲染。
- **归因可视化**：驱动瀑布 / 主因贡献条形 / 因子占比环形 / 下钻树，Vue3 + ECharts 呈现。

- **语义层优先（架构反转）**：命中语义层 → LLM 不在 SQL 生成路径上；口径表达式来自配置，响应带
  `path=semantic`、负责人、版本、数据来源。**口径外一律明确拒绝**（`matched=false` + 可读原因），
  不存在"降级生成未认证 SQL"的第二条路径。

### 架构红线：生成链路坚决不放 Agent

**"口径 → SQL"这一段永远由配置 + 编译器确定性产生，LLM 不得进入**——这是整个项目的卖点所在，
不是实现偏好：

- **可审计**：审计要能回答"这个数怎么来的"。LLM 生成的 SQL 只能被信任，不能被复核。
- **零口径漂移**：同一问句今天与明天必须编译出**逐字相同**的 SQL，否则"口径一致"是空话。
- **零 token**：主路径一旦花钱，覆盖率与成本就成反比，产品叙事整个倒过来。

一旦破了这条线，坍缩方式很具体：语义层从"认证源"降级为"提示词上下文"，治理面（口径冲突检测、
负责人/版本、未认证标注）随之**失去作用对象**——你无法对一段自由生成的 SQL 说"它违反了哪个口径"。
**治理论证依赖确定性，二者不是并列关系。**

红线边界是**显式且有测试守着**的（`tests/test_semantic_redline.py`，3 项）：

| 区域 | 内容 | 谁说了算 | 实测 |
|---|---|---|---|
| **生成区（红线内）** | `QuerySpec` → SQL | 配置 + 编译器 | 5 个 spec × 5 次编译**逐字相同**；毒化 LLM 走到编译器完全无感 |
| **判断区（允许 LLM）** | 自然语言 → `QuerySpec`（意图识别）、归因拆解、要不要继续下钻、升不升级 | LLM + 关键词/规则兜底 | 主路径唯一 LLM 触点：`_llm_match ← match ← answer`；产物带 `match_method` 可指认 |

> **实测数据（离线，可复现）**：不接 LLM、纯关键词匹配在 **88 条**业务问题上是 **指标认错 0 条**——
> 标注口径内 77 条只漏 **3 条**（"有没有 / 是不是"这类否定句式被守卫拦下），另 **5 条**是语义层确实没有的口径、
> **6 条**是"指标命中但维度组合不受支持 / 复购率客户级历史口径不支持品类"的**正确拒绝**。因此这批问法上，
> 意图识别这一层的 LLM 调用并非必需：关键词词表是**覆盖率的瓶颈**而非准确性的瓶颈，而它可被度量——
> 线上开启 LLM 时只对未命中问法补识别（见 `eval_product --llm` 对照），这也正是下一代改进方向（关键词优先、LLM 仅补未命中）。

- **治理面**：口径冲突检测（四类场景：同名不同式 / 同式不同名 / 版本漂移 / 近义不同式）、口径解释、PII 掩码、表列权限、审计留痕、行级权限（RLS-lite）。
- **分析闭环**：异常归因按"维度贡献/乘法因子"拆解，支持**逐层下钻**（追问"那 SP 为什么跌"会自动深挖），
  异常阈值可配、自动带负责人进 HITL。归因查询失败会挂 `dim_errors` 并在结论中显式提示，不把"查不到"当"无波动"。
- **交付物**：带**口径说明**的 Markdown 报告 + CSV + Word（直接文件流下载）+ 订阅告警（与归因共用阈值口径）。
- **产品指标**：语义层命中率 / 口径外占比 / 认证率等，见"产品指标"一节（可复跑）。
- **组件评测**：业务语义层命中/治理护栏、归因决策评测、产品指标，以及**归因命中率（注入式真因）**，见 [`docs/evaluation.md`](docs/evaluation.md)（均可复跑）。

---

## 功能总览

| 页面/能力 | 说明 |
|---|---|
| 🧪 分析演示（Vue3 + ECharts） | **主前端页面**：六 Agent 分析链可视化 + 归因/下钻/决策，SSE 流式（`web/`）；**v2 纸墨双主题**（默认暖纸浅色，可切曜石深色并记忆偏好；顶栏/登录页均可切换）、**结论先行 verdict 卡**（大号环比 + 当期/上期 + 证据带）、**反事实推演**（拖动主因影响比例，线性敏感性模拟，纯前端不算因果）、**会话记忆可视化**（回显 metric/time_spec/dims/last_drill）、**分享图卡 PNG**（Canvas 本地绘制，1200×675，不上传，纸感版式）、**图表 PNG 导出**、**报告/SQL/结论文本一键复制 + toast 反馈**、**⌘K 命令面板**（历史/口径/页签搜索 + 焦点陷阱/Esc 还原）、**页签与问题写入 URL hash**（`#/governance?q=…`，刷新/分享链接不丢状态）、**流式分析可中止 / 断流可重试**、**账号菜单外点/Esc 关闭**、窄屏自适应 |
| 🛠️ 治理 / 复核看板（Vue3） | **前端页签**：并发拉取口径冲突 / HITL 待办 / **SLA 超期升级** / 口径确认记录 / 订阅规则五格展示（含 admin「SLA 巡检」按钮） |
| 💼 我的工作台（Vue3 + API） | **前端页签**：查询历史（按调用者隔离）+ 收藏（**可一键复跑**回填分析台）+ 反馈（👍/👎 + 备注）+ **admin 坏例标注闭环**：`GET /api/feedback/export` 导出**待标注候选集**（gold 全空、不落盘）→ 页面填 `expect`/`metric`/`dims`/`note`（`POST /api/feedback/annotations`，后端校验取值域与登记）→ `GET /api/feedback/annotations/export` 导出评测集同构 JSONL → `python tools/merge_annotations.py --input <file>`（默认 dry-run，去重+备份，`--apply` 才写）。**系统不推断真值** |
| ⚙️ 指标中心（Vue3 + API，写操作限 admin） | `metric_store` 的指标/维度/别名增删改与校验，经 `POST /api/metrics/upsert`、`DELETE /api/metrics/{key}`、`POST /api/metrics/dimensions/upsert`、`DELETE /api/metrics/dimensions/{key}`、`POST /api/metrics/aliases`、`DELETE /api/metrics/aliases/{name}` 暴露；**新增前端页签「指标中心」**：列表回显完整口径定义（`from_clause`/`where_core`/`join_clause`/`weight_metric`/`labels` 等，编辑保存不丢字段）、表单增删改、口径版本历史与回滚（回滚仅 admin） |
| 🔐 登录与身份（API + 独立认证页） | `POST /api/auth/login`（口令校验→签发随机会话 token）、`POST /api/auth/register`（自助注册，**角色强制 analyst**、请求体 `role` 无效，注册即登录）、`POST /api/auth/logout`（即时撤销）、`GET /api/auth/me`；**登录失败锁定**（按用户名连续失败 `SQLPA_LOGIN_MAX_FAILS` 默认 5 次 → 锁 `SQLPA_LOGIN_LOCK_SECONDS` 默认 300 秒，成功登录清零，锁定期间即使口令正确也 429）；**多设备会话管理**：`GET /api/auth/sessions` 列出有效会话（仅 8 位指纹，不返回 token 明文，标记 current）、`DELETE /api/auth/sessions` 登出所有设备（撤销该用户名下全部会话，含本次）；admin 另有 `GET/POST /api/users`、`PATCH /api/users/{name}`（改角色/停用/重置口令）、`DELETE /api/users/{name}`：最小口令策略（≥8 位且含字母数字）、不可改自己、不可移除最后一个可用 admin、删号即撤销其会话；前端先过**独立登录/注册页**（账号口令 / 注册 / 访客进入；静态 `SQLPA_API_TOKENS` 仅作服务凭据供脚本/CI 在请求头 `X-API-Token` 携带，登录页不暴露入口），进入后所有请求带 `X-API-Token`，顶栏提供「退出登录 / 登出所有设备」 |
| 💼 业务取数（API + 页面） | `POST /api/query`：口径内→配置公式硬约束（🛡️认证）；口径外→明确拒绝并给出可操作原因；`POST /api/query/csv` 返回 **CSV 附件流**（不落盘、不接受路径参数）；分析台新增「同步取数」卡片：直接取数 + 下载 CSV（不走六阶段分析） |
| 🧭 多 Agent 分析（API） | `POST /api/analyze`、`/api/analyze/stream`、`/api/analyze/report`：六 Agent 编排 + SSE + 报告导出（Word 走文件流） |
| 📈 指标口径治理（API） | `GET /api/governance/conflicts`（冲突检测）、`GET /api/metrics/history`（变更历史）、`GET /api/metrics/lineage`（表/列血缘）、`POST /api/metrics/rollback`（回滚，仅 admin） |
| 🚨 HITL 工单闭环（API + CLI） | `GET /api/hitl`、`/api/hitl/{id}/history`、`POST /api/hitl/{id}/decide`、`/api/hitl/{id}/verify`（重跑验证）；**SLA**：`GET /api/hitl/escalations`（超期/临期）、`POST /api/hitl/sweep`（admin 巡检）；定时走 `tools/run_hitl_sla.py`（cron） |
| 🔔 订阅告警（API + CLI） | `GET/POST /api/subscriptions`、`DELETE /api/subscriptions/{id}`、`POST /api/subscriptions/check`；调度走 `tools/run_subscriptions.py`（cron）+ console/file/webhook 投递 |
| 🗄️ 数据源管理（API + 页面，写操作限 admin） | `GET /api/datasources`（掩码列表）、`POST /api/datasources`（注册，口令加密落盘、只写不读）、`DELETE /api/datasources/{id}`（内置 SQLite 不可删）、`POST /api/datasources/test`（试连：MySQL/PG 复用方言层只读 `ping()`，SQLite 用 `mode=ro` URI；**不落盘**且超时 1~30s 可配）；前端「系统管理」页可注册/试连/删除 |
| 📜 查询历史 / ⭐ 收藏 / 👍 反馈 | 已暴露端点（`GET /api/history`、`GET/POST /api/favorites`、`DELETE /api/favorites/{id}`、`GET/POST /api/feedback`、`GET /api/feedback/export`）+ 前端**我的工作台**页签（历史按调用者隔离，收藏可复跑，admin 可导出坏例候选集） |
| 💰 LLM 成本 / 延迟（API + 看板） | `GET /api/llm-usage?days=`（仅 admin）：调用数/失败数/token/成本 + p50/p95/max 延迟 + 按模型分组；每次真实调用明细落 `llm_calls`（append-only），治理看板展示近 7 天 |
| 🧵 分析 trace（API + 工作台时间旅行） | 每次 `/api/analyze` 的完整 SSE 事件流水落库（`analysis_traces`，append-only）：`GET /api/analyze/traces`（摘要）、`GET /api/analyze/trace/{analysis_id}`（**重放**，不重调 LLM/不重算）、`GET /api/analyze/session-memory`（会话记忆只读回显）；工作台**时间旅行播放器**：进度条 / 上一步 / 下一步 / 播放暂停，Agent 节点随事件逐帧点亮 |
| 🚨 主动异常巡检台（API + CLI + 页面） | `GET /api/watch/latest`（只读最新快照）、`POST /api/watch/run`（仅 admin 立即巡检）；`watch_snapshots` 表整批落快照，复用 `check_subscriptions` 的阈值 + 显著性门控（与人工归因同口径）；调度走 `tools/run_watch.py`（cron）；分析台卡片展示告警/抑制/正常，点告警带问题进分析台（仍走口径确认门禁）。**轮询快照，非实时流式监控** |
| 🗃️ 存储后端信息（API + 系统管理页，仅 admin） | `GET /api/storage-info`：后端类型 / 库路径 / journal 模式 / busy_timeout；如实声明**目前仅实现 SQLite**（`SQLPA_STORAGE_BACKEND`，配成未实现的后端**立即报错**而非静默降级） |
| 🛠️ 系统管理（Vue3 + API，仅 admin） | 第 5 个页签：数据源注册/试连、用户管理（建号/改角色/停用/重置口令/删除）、**审计日志分页浏览**（`GET /api/audit`，来自权威 SQLite sink）与存储事实；写操作全部留痕 |
| 📜 审计（API） | `GET /api/audit?limit=&offset=` 分页读权威 SQLite（非 JSONL 镜像）；admin 看原文，非 admin 脱敏 |
| 🩺 可观测性 / 性能基线 | 每个响应回写 `X-Request-ID`（合法客户端值透传、否则生成 16 位 hex，拒绝含换行/超长值防日志注入）+ `sqlpa.access` 一行 JSON 访问日志（method/path/status/duration_ms/request_id）；`tools/bench_api.py` 产出进程内性能基线，口径与表格见 [`docs/performance.md`](docs/performance.md) |
| 🔌 REST API | FastAPI：`/api/query` `/api/metrics` `/api/audit` `/api/datasources` `/api/auth/*` `/health`，Swagger 在 `/docs` |
| 🎯 外部公开基准 | `evaluation/eval_external_bank.py`（Spider dev `world_1`）+ `evaluation/eval_external_multi.py`（跨库 6 域：car_1 / flight_2 / employee_hire_evaluation / tvshow / cre_Doc_Template_Mgt / dog_kennels，6 份 YAML、0 行引擎改动）：第三方问题+gold SQL 判对错；覆盖率/覆盖内正确率/拒答归因 |
| 🛡️ 外部对抗语料 | `evaluation/eval_sandbox_external.py`：76 条破坏性 + 23 条只读语料（含跨方言），报拦截率/**误杀率**/库不变性 |

> 📂 **目录结构**（含 `apiroutes/` 路由层、`src/sqlpa/` 模块、`tests/`、`evaluation/` 详解）
> 见 [`docs/architecture.md`](docs/architecture.md)。

---

## 系统架构

![系统架构](docs/architecture.png)

> 上图是四层架构总览（交互层 / 编排层 / 语义层+执行层 / 治理与交付），下面是同一结构的**数据流细化**：

```mermaid
flowchart TD
    U[业务人员] --> FE[Vue3 分析页 / REST 调用方]
    FE -->|POST /api/query| SVC[service.answer 统一入口]
    SVC --> FU[多轮追问改写<br/>指代消解]
    FU --> MAT[MetricMatcher<br/>指标+同义词/别名<br/>+关键词兜底]

    MAT -- 口径内 --> CMP[compiler.compile_spec<br/>确定性编译 SQL]
    MAT -- 口径外/组合不支持 --> REJ[明确拒绝<br/>给出可操作原因]

    CMP --> AUTH[check_access<br/>表列权限 + SELECT * fail-closed]
    AUTH --> SBX[只读沙箱执行<br/>只读连接+超时+单语句+行数上限]
    SBX --> MASK[mask_result<br/>PII 掩码]
    MASK --> AUD[(审计 append-only<br/>JSONL + SQLite)]
    MASK --> CH[自动图表 + 认证徽章]

    FE -->|POST /api/analyze/stream| ORC
    subgraph ORC[LangGraph StateGraph 六 Agent 分析编排]
        R[RouterAgent<br/>意图分流] --> E[ExecutorAgent<br/>确定性取数+权限+审计]
        E -- 取数成功 --> A[AttributionAgent<br/>归因下钻/因子分解]
        E -- 失败或越权 --> X[executor_reject]
        A --> C[ConclusionAgent<br/>诊断结论+依据]
        C --> D[DecisionAgent<br/>告警→负责人→HITL]
    end
    ORC --> SBX
    C -. 唯一真实 LLM 触点 .-> LLM[LLM: DeepSeek / OpenAI 兼容]
    D --> HITL[(HITL 工单<br/>待确认→处理中→已修复→已验证/误报)]
    D --> DEL[带口径报告 / CSV / 订阅规则]

    SBX --> DB[(SQLite / MySQL / PostgreSQL)]
```

> 关键设计：**推理交给 LLM（意图识别、归因讲解），执行/比对/护栏/口径公式交给确定性代码**——
> 杜绝大模型算错或篡改业务口径。生成链路（QuerySpec → SQL）**零 LLM**；
> 六 Agent 里只有 `ConclusionAgent` 与归因动作决策真的调 LLM，其余是确定性函数（README 不把它包装成六个智能体）。
> 取数链与分析链走**同一套**权限、掩码、审计与编译口径——不存在"分析入口绕过治理"的第二条路。

---

## 快速开始

> **开箱即跑**：仓库自带一份**样本库** `data/sample/olist_sample.db`（2.2MB，按天抽样覆盖 634 天）。
> `git clone` 之后**不需要下载 66MB 真实数据**，`pytest` 与前端演示都能直接跑。
> 需要全量口径时再按 [`docs/architecture.md`](docs/architecture.md) 说明导入真实 Olist（评测数字以全量库为准）。
> 归因在**真实全量库**上的命中率证据见 `evaluation/reports/attribution_full.md`；
> 外部公开基准与外部对抗语料的证据见 `evaluation/reports/external_bank_world_1.md`、`evaluation/reports/sandbox_external.md`。

```bash
git clone <repo> && cd <repo>
pip install -r requirements.txt
pytest tests -q                          # 全量离线测试（无需 Key、无需外部数据）
python evaluation/run_all.py             # 一次跑完全部 9 条离线评测线，汇总落 evaluation/reports/overall.json
```

### 方式一：一键启动（推荐）

```bat
start_api.bat        # 后端 http://localhost:8000/docs （生产/演示，不热重载）
start_api_dev.bat    # 后端（开发模式，带 --reload，改代码自动重启）
start_web.bat        # 前端 http://localhost:5173
```
或手动：`.venv\Scripts\python.exe -m uvicorn api:app --port 8000` + 在 `web/` 下 `npm run dev`。
前端在 **5173** 打开后，输入「2018年6月 GMV 为什么比上月跌？」即可看到六 Agent 流式执行 + 归因可视化 + 决策闭环。

> 也可用容器一键部署完整前后端：`docker compose up -d`，随后访问 `http://localhost:8080`。
> 镜像基于 `python:3.12-slim`、非 root 运行并带健康检查；状态目录 `/app/data` 挂命名卷 `sqlpa_data`
> （`docker compose down` 重建容器不丢用户/会话/审计/HITL/报告，`down -v` 才清空）；web 等 api 健康后再启动。
>
> 🔐 **登录 / 注册**：前端启动后先进入独立认证页；可注册 analyst 账号、用账号口令登录，
> 后端未启用鉴权时点「以访客身份进入」即可演示（默认最小权限 analyst）。
> 需要"审计记到人"用真实账号登录；需要管理员则显式设 `SQLPA_BOOTSTRAP_ADMIN_USER/PASSWORD`。
> 静态 `SQLPA_API_TOKENS="tokenA:admin,tokenB:analyst"` 是**服务凭据**（供脚本/CI/curl 在请求头 `X-API-Token` 携带），
> 不作为登录页入口；浏览器端统一走账号登录（可注册 analyst，或由管理员建号）。
>
> ⚠️ **部署边界**：以上脚本与 `docker-compose.yml` 默认**单 worker** 启动（容器可用 `SQLPA_WORKERS` 调大，如 `SQLPA_WORKERS=2 docker compose up -d`）。SQLite 已开 **WAL + busy_timeout**
> （`storage._conn()`，可用 `SQLPA_SQLITE_JOURNAL_MODE` / `SQLPA_SQLITE_BUSY_TIMEOUT_MS` 覆盖），会话记忆与限速计数均已落库：
> 因此**各 worker 指向同一 `data/app.db`** 时，并发读写可用且状态一致（单进程重启亦可续）。
> 存储后端由 `SQLPA_STORAGE_BACKEND` 声明（默认 `sqlite`，**目前仅实现 SQLite**；配成未实现的后端会立即报错，
> `GET /api/storage-info` 可核对实际后端）。仍不建议依赖"多机共享同一文件"横向扩容，跨机应改用 Redis 等共享存储。

### 方式二：本地（完整）

```bash
pip install -r requirements.txt
cp .env.example .env       # 填 LLM_API_KEY（DeepSeek/OpenAI兼容）；不填则离线模式

# 离线测试（无需 Key、无需外部数据）
pytest tests -q

# 前端（Vue3 + ECharts）
cd web && npm install && npm run lint && npm run test && npm run dev   # http://localhost:5173

# FastAPI 后端
uvicorn api:app --port 8000

# 真实 LLM 联调冒烟（在 Olist 上走完整六 Agent 分析链；无 Key 可加 --dry）
py tools/verify_real_llm.py

# 归因命中率评测（注入式真因，Ground Truth by Construction）
py evaluation/eval_attribution.py
```

### REST API 示例

```bash
curl -X POST http://localhost:8000/api/query \
  -H "Content-Type: application/json" \
  -d '{"question": "各个品类的GMV", "role": "analyst"}'
```

返回含 `mode`(metric)、`certified`(是否口径认证)、`sql`、`columns`、`rows`、`agent_trace`（多Agent编排链路）。

---

## 评测指标一览（9 条离线评测线，一次跑完）

> 跑法：`python evaluation/run_all.py`（**9 条线全部离线确定性、无需 API Key、可复现**），
> 汇总落 `evaluation/reports/overall.json`；加 `--llm` 再跑第 10 条 LLM 对照（无 Key 时显式标注"未运行"，不静默跳过）。
> CI 里这 9 条线由 `run_all.py` 一步跑完（`.github/workflows/ci.yml`）。
> 下表数字来自**真实 Olist 全量库**上的一次实跑，可逐条复算核对。**逐线方法学与口径说明见 [`docs/evaluation.md`](docs/evaluation.md)。**

| # | 评测线 | 关键指标 | 结果 | 产物 |
|---|---|---|---|---|
| 1 | 业务语义层（口径 / 治理护栏） | 口径内命中率 · 公式防篡改拦截率 · 权限拦截率 · PII 掩码覆盖率 · 审计覆盖率 | **100% × 5** | `business.json` |
| 2 | 产品模式（北极星=语义层命中率） | 语义层命中率 · 口径内执行成功率 · 指标/维度识别准确率 · 认证率 | **87.5% (77/88)** · 100% · 100% · 100% · 100% | `product.json` |
| 3 | 归因决策（离线规则基线） | 决策准确率（判定题数） | **80.0%**（判定题 10） | `decisions.json` |
| 4 | **归因三维定位（注入式真因）** | analyze 命中率 · top-3 · drill 命中率 · 量价因子分解命中率 · **异常标记召回** | **56.7%** · 83.4% · **49.5%** · 96.0% · **79.5%**（异常标记召回） | `attribution.json` |
| 5 | 告警质量（阈值 vs 阈值+统计门控） | 阈值告警率 · 门控抑制率 · 月长假象占比 · **构造真值假阳性率（阈值-only→门控）** | **77.8%** · 57.1% · 16.1% · **66.7% → 0.0%**（召回 100%） | `alert_quality.json` |
| 6 | 沙箱外部对抗语料（99 条） | 危险语料拦截率 · 只读误杀率 · 库不变性 · 过滤值转义合规率 | **100%** · 0.0% · 文件 sha256 与行数**一字未变** · 100% | `sandbox_external.json` |
| 7 | 第三方公开基准（Spider dev `world_1`, N=120） | 覆盖率（开发集口径） · 覆盖内执行正确率 · **敢答且答错** · 拒答率 | **30.8%** · 100% · **0** · 69.2% | `external_bank_world_1.json` |
| 8 | **过程级 Agent 指标（编排效率）** | 工具选择准确率 · 平均步数 · 无效步骤率 · 假设命中率@k · 门控节省率 | **100% (9/9)** · 6.67 步 · **1.6%** · **100% @1/3/5** · **50% (3/6)** | `process.json` |
| 9 | **控制面质量（L1 受限规划循环 + L2 假设验证环）** | 越界次数 · 非法脚本拦下率 · schema 校验准确率 · 真因假设命中率 · 假设误否率 · 判官 LLM 调用 | **0** 越界（硬上限 4）· **100% (4/4)** · **100% (11/11)** · **100%** · **0%** · **0 次** | `planning.json` |
| 10 | （可选，需 Key）确定性引擎 vs 纯 LLM（**端到端**） | 引擎 top@1 − 纯 LLM top@1 · 配对 McNemar p · 配对 bootstrap 95% CI | **0.0%**（**扩样后同题池** 19 个月×Top-5×两档，N=307：引擎 **174/307 = 56.7%** = 纯 LLM **174/307 = 56.7%**，逐题一致 **307/307 = 100%**；McNemar b=c=0, **p=1.000**，bootstrap CI [0.0%, 0.0%]；两臂 Wilson 95% CI 均 [51.1%, 62.1%]；LLM SQL 可执行/口径正确各 **307/307**、top@3 **256/307 = 83.4%**；模型 `deepseek-v4.1-flash-1017`） | `attribution_llm_e2e.json` |

**怎么读这张表（避免把数字读成"好看的假数据"）**：

- 第 4 条本轮已**扩样为 19 个月 × 头部段**（2017-02~2018-08 共 19 个月 × 每期每维 Top-5 段 × 60%/90% 两档注入）：
  380 条注入 / **307 条有效**（73 条低于阈值 N/A），top-1 **56.7% (174/307)**、top-3 83.4%、top-5 88.0%；
  同口径全量分母（含 N/A）174/380 = 45.8%。仍要**拆成两个口径读**，别读成"引擎有 43% 是错的"：
  - **引擎保真度（引擎的错）**：引擎算出的逐段 delta 表与评测侧独立 SQL 真值表**逐题一致 307/307（最大绝对差 0.0）**，
    排名也**逐题一致**；drill 侧同样**名次完全一致 95/95**。归因算术与排序没有被测出错误。
  - **注入支配率（基准的构造性质）**：56.7% 是"注入段恰好成为该维 |delta| 第一"的题占比。扩样后覆盖 19 个月、
    Top-5 头部段与两档强度，其余题里注入段会被真实波动/其他段压过——**真值表第一主因是自然波动，引擎没有排错**。
    分档 top-1：60% → 48.4%（74/153），90% → 64.9%（100/154）；分维度：state 53.2%（83/156），category 60.3%（91/151）。
    所以这个数字衡量的是"注入动作能否压过真实波动"，随期/段/强度波动（扩样前 3 期单档 60% 的 53.6% 已被本口径替代）。
  - **异常标记召回 79.5%（244/307）**：这才是 A1 补上的能力——引擎不只报"谁动得多"，还给每个分段算
    `z = |该段 delta| ÷ 该段自身历史相邻月 delta 的 pstdev`，`z≥2.0` 标为**异常段**并进 `abnormal_drivers`
    （z≥1.5 时 83.4%、z≥2.5 时 76.5%，阈值在 `settings.yaml` 可调）。133 条未中 top-1 的题里 **74 条被标异常**：
    即使第一名被自然波动占走，系统仍能指出"被注入的这段本身异常"。**主排序不变**（仍 |delta| 降序），
    显著性只是并列的第二把尺子，不改已有数字。
  - drill **49.5% (47/95)**（top-3 70.5%）：扩样后为 19 期 × Top-5 州 × 州内当期第一大品类，仍用**专用强档 90%**
    （与 analyze 的注入档解耦）。两项独立证据标明**不是引擎排序错**：排序一致性 **95/95 = 100%**；
    "注入靶点确已成为真值第一"的 **47 题引擎全中（47/47 = 100%）**，其余 48 题靶点本身不是真值第一（构造难度）；
    路径内显著性召回 61.1%（58/95）。
  - 因子分解 **96.0% (73/76)**（19 期 × 2 档 × 量价两因子）：73 条满足"main_factor 正确且注入因子 share≥0.5"；
    3 条未中均发生在 2017-02 / 2017-11 的客单价注入（量价贡献异号抵消、净变动很小，份额被放大且 main_factor 落到 order_count），
    尺子未放宽。

- 第 3 条 80.0% 是**离线规则基线**（不接 LLM 时判断题判不出）；接真实 LLM 的值另有 `decisions_llm.json`
  （50 条集实测 **82.0%**，`llm_value = +2.0pt`，判断题 0/10 → 8/10；模型 `deepseek-v4.1-flash-1017`，
  LLM 实际调用 28/50 次，其余 22 次由规则/门控零 token 短路）。
- 第 5 条分两段：段 A（真实数据、无真值）报"告警量的下降与成因结构"；段 B 用**注入式构造真值**给出
  真 FP/FN —— **阈值-only 假阳性率 66.7% → 统计门控后 0%、召回仍 100%**（是**构造分布**下的值，不等于真实流量分布）。
- 第 7 条 30.8% 是**开发集覆盖率**（`world_1` 属 dev 集，建层时看过题面），**不冒充泛化指标**；
  真正与"是否看过题面"无关的是"覆盖内执行正确率 100%"与"敢答且答错 = 0"。
  A2 把覆盖率从 25.0% 抬到 30.8%（**+7 题、零新增错答**）：5 题靠通用算子（多指标并列 /
  跨指标 HAVING）、2 题靠域配置登记补齐（词形别名 / 指标映射）；`external_bank_world_1.json`
  的 `a2_comparison.newly_covered` 逐题列出，可与 `external_bank_world_1.baseline.json`
  （A2 前快照）复跑核对。结果列按指标**登记顺序**确定性输出，题面并列顺序与之冲突时
  **fail-closed 拒答**（如 29/30），判分尺子一字未改。详见 `docs/evaluation.md`。
  另已扩到 **Spider dev 跨库 6 域试点**（`car_1` 92 / `flight_2` 80 / `employee_hire_evaluation` 38 /
  `tvshow` 62 / `cre_Doc_Template_Mgt` 84 / `dog_kennels` 82 题）：
  覆盖 **77/438 = 17.6%**（分库 26.1% / 11.2% / 31.6% / 9.7% / 16.7% / 14.6%，宏平均 18.3%），
  覆盖内正确 **77/77 = 100%**、**wrong 0**；每域只加 YAML（`config/semantic_*.yaml`）、内核 0 行改动——
  仍是 **dev 集口径**，不冒充 held-out 泛化。
- 第 8 条是**过程级指标**（与"结果对不对"正交）：工具选择 **100% (9/9)**、平均 **6.67 步**、
  无效步骤率 **1.6%**（仅 1 次合法路由拒绝，无硬异常/失败产物）、真因均落在候选**第 1 名**（@1/3/5 = 100%）、
  下钻决策 **50% 由确定性规则/门控直接给出、不消耗 LLM token**。它是 L4 决策轨迹（候选/选中/被拒+原因/门控）的下游产物 ——
  **量的是"编排效率与决策可解释性"，不是业务正确率**；该注入式真因库为自建小库，非 Olist 真实流量分布。
- 第 9 条是**控制面质量**（L1 受限规划循环 + L2 假设验证环），全离线、注入式真因小库 + 脚本化 mock LLM：
  **硬上限 4 步越界 0 次**、长脚本被**截到上限**、非法脚本（越权算子/越界维度/坏参数）**100% 拦下 (4/4)**、
  schema 校验 **11/11 正确**、无 LLM 时规划器**整块剪枝**（逐字回落旧线性链）；
  假设环里真因假设 **100% 被 verified、误否 0%**、真因**证据排序第一 100%**、结构不成立的假设（不存在取值/越界维度/未知因子）**100% 被否**，
  且**判官 0 次 LLM 调用**——证明"控制面智能"是**可量化的工程能力**，不是叙事。
- 第 10 条是**可选的 LLM 对照**（`run_all.py --llm`，需 Key；本轮用
  `eval_attribution_llm_baseline.py --mode e2e --limit 0 --workers 4 --model deepseek-v4.1-flash-1017` 实跑）：
  **端到端**口径——只给问题、schema 与口径文字，纯 LLM 自己写 SQL、评测侧执行后再判分（不再喂预聚合表）。
  **已覆盖扩样后同一题池**（19 个月×Top-5×60%/90% 两档 → 380 注入/307 有效，71 层全量 `--limit 0`，307 条有效题）：
  两臂**逐题同答案 307/307 = 100%**（各 174/307 = 56.7%，两臂 Wilson 95% CI 均 [51.1%, 62.1%]；
  差值 0.0%，McNemar b=c=0 → p=1.000，配对 bootstrap 95% CI [0.0%, 0.0%]），
  LLM 的 SQL **可执行 307/307、口径正确 307/307**、top@3 **256/307 = 83.4%**。
  结论是"**无差异**"而非"引擎更准"（扩样后 307 题 CI 已收窄，不再是 n=28 的宽区间），
  引擎的价值在**可复现 / 零 token / 永不弃权 / 每个数字可追溯**。
  旧 `--mode table`（喂预聚合表，旧 28 题口径：15/28 对 15/28）只证明单步算术等价，
  单独产物 `attribution_llm_baseline.json`，**不作为主结论**
  （方法与取舍见 [`evaluation/reports/attribution_full.md`](evaluation/reports/attribution_full.md) 4/4b 节）。

---

## 测试与 CI

```bash
pytest tests -q --cov=src/sqlpa --cov=apiroutes   # 全量离线测试 + 覆盖率（本地基线约 88%，CI 门槛 80%）
```

- **测试范围**：沙箱安全 / 查询超时 / 配置化 / 方言适配 / 多Agent编排 / 分级放行 / 多轮 / 图表 / 指标CRUD / 数据源 / REST API /
  权限与掩码 / 行级权限 / 业务语义层 / 治理闭环 / 语义层编译器 / 语义层红线契约 / 口径真值对照 / 归因可加性与日历口径 /
  量价分解 / 统计门控 / 审计与可观测性 / 凭据加固 / 指标版本历史 / 订阅告警 / 归因下钻 / 归因决策 / 因子分解 / 交付物 /
  外部语料接入 / QuerySpec 表达力（算子白名单 / 集合 / 区间 / HAVING / 否定反连接 /
  多指标并列 / 跨指标 HAVING / 第二个域的换域验证）。
- **数据**：依赖真实 Olist `data/olist/olist.db`；依赖真实库的用例在缺数据时**跳过**（`real_olist_db` / `sample_db` fixture），
  公开 CI 上不会把"环境缺数据"误报成"代码回归"。纯逻辑用例用自建小库。
- **GitHub Actions**（`.github/workflows/ci.yml`）：统一 Python **3.12**；依赖版本已锁定（`requirements.txt` 均带 `==`）；
  `ruff check` 静态检查（`pyproject.toml` 最小规则：语法错误/未定义名称/重复定义）；`pytest` 带**覆盖率门槛（80%）**；
  一步 `python evaluation/run_all.py` 跑完全部 9 条离线评测线；入口脚本语法自检；
  前端 job 执行 `npm ci` + `npm run lint` + `npm run test` + `npm run build`。
- **前端包体**：ECharts 改为按需引入（仅注册 line/bar/pie + grid/tooltip/legend/graphic/axisPointer/labelLayout）+
  非首屏 tab 组件异步加载（Vite code-split）——主 JS 由约 1.2MB 降至约 **678KB**（gzip 237KB，含 v2 主题/复制/导出/hash/中止重试交互）；
  主题切换只用 CSS 变量与一个纯函数 `theme.js`，未引入 UI 框架或新依赖；前端单测 **23 项**（含 `theme.test.js` / `urlState.test.js` / `clipboard.test.js` / `toast.test.js` / `shareCard.test.js`）。
  同时修正归因图 `change_pct` 漏乘 100 的显示 bug（旧版把 -20.8% 显示成 -0.2%，v2 verdict 卡与瀑布图统一按真实百分比展示）。
- **性能基线**：`tools/bench_api.py` 在进程内 TestClient 测 `/health`、`/api/metrics`、`/api/query`、`/api/analyze`
  的 P50/P95/P99（离线确定性路径、LLM 关闭），产物 `evaluation/reports/performance_bench.json`，口径与结果见
  [`docs/performance.md`](docs/performance.md)（单机基线，非生产压测）。

---

## 诚实说明（局限与边界）

> 完整的局限声明（LLM 触点、统计门控近似性、安全边界、外部基准 dev 集口径、未实现项等）
> 见 [`docs/limitations.md`](docs/limitations.md)。核心要点：

- **所谓"六 Agent"是编排上的六个阶段**，不是六个独立智能体；LLM 触点严格限定在**控制面**（意图识别、结论讲解、受限规划循环挑算子、假设验证环提假设），**永不生成 SQL、永不直连库、永不见原始行**。
- **归因做了守恒自检与统计门控，但假阳性率仍未被精确度量**（门槛 5% 为经验值）。
- **外部基准均用 dev 集**：`world_1` 30.8% 与跨库 6 域试点（17.6%，覆盖内 100%、wrong 0）都是**开发集覆盖率，不是泛化能力**；
  held-out 需 Spider 未公开 test gold。跨库试点证明"换域只写 YAML、0 行引擎改动"可复用到 6 个独立 schema，
  但题面/dev 集可见、非独立 held-out；A2 新算子另有独立 singer/concert 域换域单测。
- **未实现**：LangGraph 原生 Checkpointer（中断恢复/时间旅行）、Chroma 长时语义记忆、数据库原生 RLS、邮件/SMS 告警通道、口令找回 / MFA（需接外部服务/企业 IdP）；**字段级血缘是设计上不做**（见 `docs/architecture.md` 不做清单，当前只做表/列级静态解析）。
  **会话级工作记忆已实现**（见上文实现状态）；指标中心可视化增删改、反馈坏例导出与人工标注闭环、数据源注册/试连、用户管理、系统管理页、同步取数与 CSV 附件流、**登录失败锁定（进程内计数）与多设备会话管理**、请求 ID/访问日志、性能基线脚本均已补齐（本轮）。
  **登录失败锁定是单进程内存计数**（多 worker 各算各的）；**可观测性是最小集**（无分布式追踪 / Prometheus 端点），**性能基线是进程内基线而非生产压测** —— 详见 `docs/limitations.md`。

## 文档索引

| 文档 | 内容 |
|---|---|
| [`docs/evaluation.md`](docs/evaluation.md) | 评测方法学、9 条评测线口径说明与复现、产品指标、决策质量、过程指标、控制面质量、EX/EM 口径 |
| [`docs/architecture.md`](docs/architecture.md) | 目录结构、业务产品模式、安全底座状态机、数据源接入、演示场景、不做清单 |
| [`docs/limitations.md`](docs/limitations.md) | 诚实说明：局限、边界与未实现项 |
| [`docs/performance.md`](docs/performance.md) | API 性能基线：测量口径、P50/P95/P99、已知瓶颈与边界 |
