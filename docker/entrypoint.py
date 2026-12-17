#!/usr/bin/env python
"""容器入口（PID 1）：确保可写数据目录与样本库就绪，然后 exec 主进程。

为什么要这个入口：
  - 数据卷（docker named volume）挂在 /app/data 上：空卷首次由镜像内容初始化；
    如果卷是旧的/被清空的，样本库 `data/sample/olist_sample.db` 可能缺失 →
    这里从镜像内种子（/opt/sqlpa/seed/olist_sample.db）恢复，保证"起得来、有数据"。
  - 运行期目录（data/reports 等）若不在卷里就先建好，避免首个导出请求因目录不存在失败。
  - 用 os.execvp 替换当前进程（不让 shell 充当 PID 1），SIGTERM 直接交给 uvicorn，
    docker stop 能优雅退出。

用 Python 写而不是 sh：仓库在 Windows 上开发，shell 脚本经 git 检出可能带 CRLF，
会让 `/bin/sh` 报 `^M` 无法解析；Python 入口不受换行符影响。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path(os.environ.get("SQLPA_HOME") or "/app")
DATA = Path(os.environ.get("SQLPA_DATA_DIR") or (HOME / "data"))
SEED = Path(os.environ.get("SQLPA_SEED_DIR") or "/opt/sqlpa/seed")


def ensure_runtime() -> None:
    """幂等地准备运行期目录与样本库；失败只告警不阻塞启动（让 /health 能起来排障）。"""
    for d in (DATA, DATA / "reports", DATA / "sample"):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"[entrypoint] 无法创建目录 {d}: {e}", flush=True)
    target = DATA / "sample" / "olist_sample.db"
    seed = SEED / "olist_sample.db"
    if not target.exists() and seed.exists():
        try:
            shutil.copyfile(seed, target)
            print(f"[entrypoint] 已从种子恢复样本库 -> {target}", flush=True)
        except OSError as e:
            print(f"[entrypoint] 样本库恢复失败: {e}", flush=True)


def main() -> int:
    ensure_runtime()
    cmd = sys.argv[1:] or ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
    try:
        os.chdir(HOME)
    except OSError:
        pass
    if os.name == "nt":
        # Windows 的 os.execv 对带空格的可执行路径有引号缺陷（如 "D:\ds harness\..."）；
        # 容器是 Linux 仍走下面的 execvp（PID 1 直接收信号），这里只是方便本机自测。
        return subprocess.call(cmd)
    os.execvp(cmd[0], cmd)   # 替换进程：信号直达主进程，不留僵尸 shell
    return 0


if __name__ == "__main__":
    raise SystemExit(main())