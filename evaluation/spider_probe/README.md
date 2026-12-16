# evaluation/spider_probe —— 仓库内可复现的第三方基准语料

## 这是什么

`eval_external_bank.py`（单库 `world_1`）与 `eval_external_multi.py`（跨库试点
`car_1` / `flight_2` / `employee_hire_evaluation` / `tvshow` / `cre_Doc_Template_Mgt` / `dog_kennels`）
的**离线可复现**语料：
把 Spider 数据集 dev 集中这些库的全部问题与对应 gold SQL，连同 sqlite 文件一起内联进仓库。

- `world_1_dev_sample.json` / `world_1.sqlite` —— `world_1` 库全部 **120** 题（单库评测）。
- `car_1_dev_sample.json` / `car_1.sqlite` —— `car_1` 库全部 **92** 题（汽车域）。
- `flight_2_dev_sample.json` / `flight_2.sqlite` —— `flight_2` 库全部 **80** 题（民航域）。
- `employee_hire_evaluation_dev_sample.json` / `.sqlite` —— 该库全部 **38** 题（人力/门店域）。
- `tvshow_dev_sample.json` / `tvshow.sqlite` —— 该库全部 **62** 题（电视节目域）。
- `cre_Doc_Template_Mgt_dev_sample.json` / `.sqlite` —— 该库全部 **84** 题（文档模板域）。
- `dog_kennels_dev_sample.json` / `dog_kennels.sqlite` —— 该库全部 **82** 题（宠物诊疗域）。
- 各 `*_dev_sample.json` 与 `dev.json` 中对应 `db_id` 的条目**逐字相同**
  （结构同一套：`db_id / question / query / sql / query_toks / …`），不抽样、不改写。
- 语料 sha256 由脚本计算并写进报告 `provenance`（`dev_json_sha256` / `db_sha256`），
  因此"这个覆盖率是在哪份语料上算的"永远可复核。

## 为什么要在仓库里放一份

完整 Spider 数据集属**仓库外**资源（3.6 MB 的 dev.json + 各库文件），
换台机器 clone 后就没有 → 评测静默跳过、README 里的数字无法复核。

`eval_external_bank.py` 的取值顺序是：
1. `--spider-root` / `SQLPA_SPIDER_ROOT` 指向的**完整** Spider 数据集；
2. 缺失时**退回本目录**的样本语料，并在报告里标注 `corpus_source=in_repo_probe`。

两者都在时才用全量；只有本目录可用时照样跑，且同一批问题（N=120）结果一致
（world_1 的全量子集本来就是 120 条，不是抽样，所以数字可直接对上）。

## 来源与许可

数据来自 **Spider: A Large-Scale Human-Labeled Dataset for Complex and
Cross-Domain Semantic Parsing and Text-to-SQL**（Yu et al., EMNLP 2018），
由 Yale LILY 实验室公开。原始许可：CC BY-SA 4.0（详见数据集官方仓库）。
本目录仅保留评测所需的最小片段（1 个库 + 该库的 120 条开发集问题），
并保留其原始内容与出处，未作改写。

## 复现

```bash
# 离线（用本目录内联语料）
python evaluation/eval_external_bank.py --report-dir evaluation/reports

# 用完整 Spider（若本地有完整数据集）
python evaluation/eval_external_bank.py --spider-root "/path/to/spider" --report-dir evaluation/reports
```

下载完整数据集的帮助见 `tools/download_data.py`（Spider 的官方分发渠道）。

## 多库扩展（换域成本量化）现状

`eval_external_multi.py` 已接入 **6 个额外域**：`car_1`（汽车）、`flight_2`（民航）、
`employee_hire_evaluation`（员工/门店）、`tvshow`（电视节目）、`cre_Doc_Template_Mgt`（文档模板）、
`dog_kennels`（宠物诊疗），每域一份独立语义层 YAML（`config/semantic_*.yaml`），**评测引擎 0 行改动**；
只运行 `eval_external_multi.py` 即可复跑：

```bash
python evaluation/eval_external_multi.py --report-dir evaluation/reports
# 无完整 Spider 时自动回退本目录 probe（报告 provenance.corpus_source=in_repo_probe）
```

**当前结果（2026-12-16；438 题 = 92 + 80 + 38 + 62 + 84 + 82，Spider dev 公开集）**：

| 库 | 题数 | 覆盖 | 覆盖率 | 覆盖内正确 | 敢答且答错 |
|---|---:|---:|---:|---:|---:|
| car_1 | 92 | 24 | 26.1% | 24/24 | **0** |
| flight_2 | 80 | 9 | 11.2% | 9/9 | **0** |
| employee_hire_evaluation | 38 | 12 | 31.6% | 12/12 | **0** |
| tvshow | 62 | 6 | 9.7% | 6/6 | **0** |
| cre_Doc_Template_Mgt | 84 | 14 | 16.7% | 14/14 | **0** |
| dog_kennels | 82 | 12 | 14.6% | 12/12 | **0** |
| **合计** | **438** | **77** | **17.6%**（宏平均 18.3%） | **77/77 = 100%** | **0** |

说明（如实）：
- 所有库均属 **Spider dev**（公开开发集，不是 held-out 官方 test），覆盖率是
  **跨库开发集覆盖**，不能冒充泛化准确率；覆盖内正确率与"敢答且答错=0"由 gold SQL
  独立执行结果裁定，不因"看过题面"自动变好。
- `flight_2` 覆盖率低有明确数据原因：`flights.SourceAirport/DestAirport` 与
  `airports.City` 在原库里带前后空格（如 `' APG'`、`'Aberdeen '`），gold SQL 用未去空格
  字面量会返回 0 行（这是脏数据边界）；该域的语义层因此收窄到 clean 的航司/航班计数，
  不强行覆盖会导致列序/连接语义错位的问法。
- 新增 3 域只覆盖当前"单指标聚合"能力边界内能精确匹配且列序/结果与 gold 一致的问法：
  `tvshow` 按编剧计数、按语言过滤计数、按导演分组计数；`cre_Doc_Template_Mgt` 文档/模板/段落/去重模板与
  类型/文档名过滤计数；`dog_kennels` 治疗犬只/专业人士计数、平均年龄、最年长犬只年龄、最高收费金额。
  投影、argmax 实体、集合运算、HAVING 返回 id、gold 为 `(维度, 计数)` 列序的分组题不强行覆盖。
- 其余 13 个 Spider dev 库（如 `concert_singer` / `battle_death` / `voter_1` 等）与
  Spider 训练库、BIRD/CSpider/DuSQL 等尚未接入；扩展时只需再加 probe + 语义层 YAML。
- 外部许可：Spider 为 **CC BY-SA 4.0**（Yale LILY），本目录仅保留评测所需最小片段，未改写。
