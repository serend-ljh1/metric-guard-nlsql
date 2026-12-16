#!/usr/bin/env python3
"""把**人工标注后**的坏例并入评测集 evaluation/business_questions.jsonl。

这是反馈闭环的最后一步，故意做成**离线显式动作**：
  1. 输入是 `GET /api/feedback/annotations/export` 下载的文件，脚本不直连生产库，
     也不接受"服务端路径参数"——避免 HTTP 请求决定往哪里写文件；
  2. 默认 dry-run，只有显式 `--apply` 才写；写前备份，按 q 去重（空白归一）；
  3. 整批校验 expect 取值域与 metric/dims 登记，任一条不合法就整批拒绝（fail-closed），
     绝不部分写入，也不自动推断任何 gold。

用法：
    python tools/merge_annotations.py --input annotated-20261209-130000.jsonl
    python tools/merge_annotations.py --input annotated.jsonl --apply
    python tools/merge_annotations.py --input annotated.jsonl --eval-file /path/to/other.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from sqlpa.business.annotation import validate_gold  # noqa: E402

DEFAULT_EVAL = ROOT / "evaluation" / "business_questions.jsonl"


def _load_jsonl(path: Path) -> List[Dict]:
    """读 JSONL；空行跳过，非法行报出文件与行号（不静默吞掉）。"""
    rows: List[Dict] = []
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"{path}:{i} 不是合法 JSON：{e}") from e
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{i} 不是 JSON 对象")
            rows.append(row)
    return rows


def _norm_q(q: str) -> str:
    """去重键：去掉所有空白，避免"各州 GMV"与"各州GMV"算两条。"""
    return "".join(str(q or "").split())


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把人工标注的坏例并入评测集（默认 dry-run）")
    ap.add_argument("--input", required=True, help="已标注用例 JSONL（从 API 下载）")
    ap.add_argument("--eval-file", default=str(DEFAULT_EVAL), help="目标评测集 JSONL")
    ap.add_argument("--apply", action="store_true", help="真正写入；缺省只预览")
    args = ap.parse_args(argv)

    src, target = Path(args.input), Path(args.eval_file)
    for p in (src, target):
        if not p.is_file():
            print(f"文件不存在：{p}", file=sys.stderr)
            return 2

    try:
        incoming = _load_jsonl(src)
        existing = _load_jsonl(target)
    except ValueError as e:
        print(f"读取失败：{e}", file=sys.stderr)
        return 2

    # 整批校验：任何一条 gold 不合法就拒绝整批，不产生半写入状态。
    errs: List[str] = []
    for i, row in enumerate(incoming, 1):
        for msg in validate_gold(row):
            errs.append(f"第 {i} 条：{msg}")
    if errs:
        print("校验失败，未写入任何内容：", file=sys.stderr)
        for msg in errs:
            print(f"  - {msg}", file=sys.stderr)
        return 2

    seen = {_norm_q(r.get("q")) for r in existing}
    to_add: List[Dict] = []
    skipped: List[str] = []
    for row in incoming:
        key = _norm_q(row.get("q"))
        if key in seen:
            skipped.append(str(row.get("q") or ""))
            continue
        seen.add(key)
        # 只输出评测契约字段，杜绝把 feedback 的 id/用户名/点踩评论带进评测集。
        rec = {"q": str(row["q"]).strip(), "expect": str(row["expect"]).strip(),
               "metric": (str(row.get("metric") or "").strip() or None),
               "dims": [str(d) for d in (row.get("dims") or [])]}
        note = str(row.get("note") or "").strip()
        if note:
            rec["note"] = note
        to_add.append(rec)

    print(f"已标注 {len(incoming)} 条；可新增 {len(to_add)} 条；重复跳过 {len(skipped)} 条")
    for q in skipped:
        print(f"  = 已存在，跳过：{q}")
    if not args.apply:
        for rec in to_add:
            print("  + " + json.dumps(rec, ensure_ascii=False))
        print("dry-run：未写入。确认无误后加 --apply。")
        return 0
    if not to_add:
        print("无新增，文件未改动。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target.with_name(target.name + "." + stamp + ".bak")
    shutil.copy2(target, backup)
    original = target.read_text(encoding="utf-8")
    merged = original if (not original or original.endswith("\n")) else original + "\n"
    merged += "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in to_add)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(merged, encoding="utf-8")
    os.replace(tmp, target)
    print(f"已写入 {target}；原文件备份于 {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
