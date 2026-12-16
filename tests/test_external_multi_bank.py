"""跨库外部基准（Spider dev 多库子集）回归测试。

断言的是机制与硬底线，不写死"覆盖率必须等于某个数"（语义层配置演化时覆盖率可变）：
  - 6 个额外域只靠各自 YAML（核心引擎零改动）即可跑完全部 dev 题；
  - 缺少完整 Spider 时自动回退仓库内 probe 语料（clone 即复现）；
  - 覆盖内执行正确率 100%、敢答且答错 = 0（出现错答必须失败）。
"""
from __future__ import annotations

import json
from pathlib import Path

from evaluation.eval_external_multi import SUITE, main

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "evaluation" / "spider_probe"


def test_multi_db_configs_and_probe_files_present():
    assert set(SUITE) >= {"car_1", "flight_2", "employee_hire_evaluation",
                         "tvshow", "cre_Doc_Template_Mgt", "dog_kennels"}
    for db, rel in SUITE.items():
        assert (ROOT / rel).is_file(), f"缺少语义层配置 {rel}"
        assert (PROBE / f"{db}.sqlite").is_file(), f"缺少 probe 库 {db}.sqlite"
        assert (PROBE / f"{db}_dev_sample.json").is_file(), f"缺少 probe 题集 {db}"


def test_multi_db_probe_fallback_zero_wrong(tmp_path, capsys):
    report_dir = tmp_path / "reports"
    rc = main([
        "--spider-root", str(tmp_path / "no-such-spider-root"),  # 强制走仓库内 probe
        "--report-dir", str(report_dir),
        "--show-wrong", "0",
    ])
    assert rc == 0, capsys.readouterr().out[-2000:]
    report = json.loads((report_dir / "external_bank_multi.json").read_text(encoding="utf-8"))
    total_expected = sum(
        len(json.loads((PROBE / f"{db}_dev_sample.json").read_text(encoding="utf-8")))
        for db in SUITE
    )
    s = report["summary"]
    assert s["n_dbs"] == len(SUITE)
    assert s["total"] == total_expected == 438
    assert s["wrong"] == 0 and report["wrong_details"] == []
    assert s["accuracy_on_covered"] == 1.0
    assert s["correct"] == s["covered"] and s["covered"] >= 70
    for db, r in report["results"].items():
        assert r["provenance"]["corpus_source"] == "in_repo_probe", db
        assert r["summary"]["wrong"] == 0, db
        assert r["summary"]["gold_exec_errors"] == 0, db
        assert r["summary"]["covered"] > 0, db
