"""SQLite 多 worker 就绪回归：WAL 日志模式 + busy_timeout。

背景：`storage._conn()` 此前用默认 rollback journal + 无 busy_timeout —— 一个连接在写
就锁住整库，并发写**立刻**抛 `database is locked`。这意味着 `--workers > 1`（或"多进程
共享同一 data/app.db"）一并发就出 500。这里回归：日志模式为 WAL、busy_timeout 生效、
多线程并发写不报错。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from sqlpa.business import storage

ROOT = Path(__file__).resolve().parents[1]


def _pragma(conn, name: str):
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def test_journal_mode_is_wal(tmpdir_clean):
    with storage._conn() as c:
        assert str(_pragma(c, "journal_mode")).lower() == "wal"


def test_busy_timeout_is_configured(tmpdir_clean):
    with storage._conn() as c:
        assert int(_pragma(c, "busy_timeout")) == storage._busy_timeout_ms() > 0


def test_env_overrides_are_respected(tmpdir_clean, monkeypatch):
    monkeypatch.setenv("SQLPA_SQLITE_JOURNAL_MODE", "DELETE")
    monkeypatch.setenv("SQLPA_SQLITE_BUSY_TIMEOUT_MS", "1234")
    with storage._conn() as c:
        assert str(_pragma(c, "journal_mode")).lower() == "delete"
        assert int(_pragma(c, "busy_timeout")) == 1234


def test_concurrent_writes_do_not_raise_locked(tmpdir_clean):
    """8 线程各写 15 条审计：WAL + busy_timeout 下不应出现 'database is locked'。"""
    errors: list = []

    def worker(tid: int):
        try:
            for i in range(15):
                storage.insert_audit({"username": f"u{tid}", "user_input": f"q{i}"})
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"并发写出现异常：{errors}"
    assert storage.count_audit() == 8 * 15


def test_multiprocess_writes_do_not_raise_locked(tmpdir_clean, tmp_path):
    """4 个独立进程各写 20 条审计（真多 worker/多进程场景）：WAL + busy_timeout 下不锁库、不丢记录。

    线程并发共享一个连接池，和 uvicorn --workers N（每个 worker 独立进程、各自打开 app.db）
    不是一回事；这里直接起子进程验证跨进程并发写。
    """
    db = tmp_path / "app.db"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from sqlpa.business import storage\n"
        "storage._DB_PATH = Path(sys.argv[1])\n"
        "for i in range(20):\n"
        "    storage.insert_audit({'username': sys.argv[2], 'user_input': f'q{i}'})\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(db), f"p{i}"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for i in range(4)
    ]
    failures = []
    for p in procs:
        _, err = p.communicate(timeout=90)
        if p.returncode != 0:
            failures.append(err)
    assert failures == [], f"多进程并发写失败：{failures}"
    old = storage._DB_PATH
    storage._DB_PATH = db
    try:
        assert storage.count_audit() == 4 * 20
    finally:
        storage._DB_PATH = old


def test_storage_and_audit_path_env_overrides(tmp_path):
    """SQLPA_APP_DB / SQLPA_AUDIT_LOG 可覆盖默认落盘位置（容器多实例/测试隔离用）。"""
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "SQLPA_APP_DB": str(tmp_path / "state.db"),
        "SQLPA_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
    }
    code = ("from sqlpa.business import storage, audit; "
            "print(storage._DB_PATH); print(audit._DEFAULT_LOG)")
    out = subprocess.run([sys.executable, "-c", code], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert Path(lines[-2]) == tmp_path / "state.db"
    assert Path(lines[-1]) == tmp_path / "audit.jsonl"
