"""
sqlpa.business.storage
======================
统一持久化层：SQLite 单文件 (data/app.db)，承载用户、审计、HITL、反馈、收藏。

替代原先 audit.jsonl / hitl.jsonl 的文件存储，支持按条件查询、分页、统计，
为"查询历史""反馈闭环""真实登录"提供数据底座。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

# 应用库路径：默认 `data/app.db`；`SQLPA_APP_DB` 可覆盖（容器把数据卷挂在 /app/data 时
# 默认路径已在卷内，无需设置；需要把状态库放到别的挂载点/测试隔离时用）。
_DB_PATH = Path(os.environ.get("SQLPA_APP_DB")
                or (Path(__file__).resolve().parents[3] / "data" / "app.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username   TEXT PRIMARY KEY,
    password   TEXT NOT NULL,          -- PBKDF2-HMAC-SHA256 + 每用户随机盐
    role       TEXT NOT NULL DEFAULT 'analyst',
    active     INTEGER NOT NULL DEFAULT 1,  -- 停用账号：保留审计归属，但禁止登录
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    query_id      TEXT,
    username      TEXT,
    user_role     TEXT,
    user_input    TEXT,
    matched_metric TEXT,
    generated_sql TEXT,
    is_success    INTEGER,
    execute_cost_ms REAL,
    result_rows   INTEGER,
    reject_reason TEXT,
    mode          TEXT,                -- metric / free
    certified     INTEGER,
    llm_calls     INTEGER DEFAULT 0,   -- 可观测性：本次查询的 LLM 调用次数
    total_tokens  INTEGER DEFAULT 0,
    cost          REAL DEFAULT 0,
    latency_ms    REAL DEFAULT 0,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs(username);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_logs(created_at);

CREATE TABLE IF NOT EXISTS hitl_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id     TEXT UNIQUE,
    username      TEXT,
    user_input    TEXT,
    matched_metric TEXT,
    owner         TEXT,
    generated_sql TEXT,
    reject_reason TEXT,
    time_spec     TEXT,                -- 异常所属时间窗（重跑验证用）
    dims_json     TEXT,                -- 异常归因维度（重跑验证用）
    status        TEXT DEFAULT 'pending',  -- pending/in_progress/fixed/verified/dismissed/reopened
    decided_by    TEXT,
    decided_at    TEXT,
    created_at    TEXT NOT NULL
);

-- HITL 状态流转历史（append-only）：每个工单"谁在什么时候把它从什么状态改成了什么"
CREATE TABLE IF NOT EXISTS hitl_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id   TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT NOT NULL,
    actor       TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hitl_history ON hitl_history(record_id);

CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    query_id    TEXT,
    username    TEXT,
    user_input  TEXT,
    generated_sql TEXT,
    rating      INTEGER,              -- 1=点赞 / -1=点踩
    comment     TEXT,
    created_at  TEXT NOT NULL
);

-- 坏例标注（人工 gold）：feedback 原行是用户原始反馈，不被标注改写；标注单独一行，
-- 便于核对"谁在什么时候把哪条坏例标成了什么"。同一 feedback_id 可重标（覆盖当前值），
-- 历史由审计表 append-only 记录（mode=annotation）。
CREATE TABLE IF NOT EXISTS feedback_annotations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id  INTEGER NOT NULL UNIQUE,
    q            TEXT NOT NULL,
    expect       TEXT NOT NULL,           -- semantic / reject / out_of_scope
    metric       TEXT,
    dims_json    TEXT NOT NULL,           -- JSON list of 维度 key
    note         TEXT,
    annotated_by TEXT NOT NULL,
    annotated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_annotations_fid ON feedback_annotations(feedback_id);

CREATE TABLE IF NOT EXISTS favorites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT,
    title       TEXT,
    user_input  TEXT,
    generated_sql TEXT,
    created_at  TEXT NOT NULL
);

-- 审计表 append-only：应用账号不得删改审计痕迹。
-- 此前 audit_logs 可直接 DELETE（实测能删掉行），"留痕"就成了君子协定。
-- 用触发器把不变性放到数据库层：即使有人拿到连接，也改不了历史记录。
CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs 为 append-only：禁止删除审计记录');
END;

CREATE TRIGGER IF NOT EXISTS audit_logs_no_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs 为 append-only：禁止修改审计记录');
END;

-- 指标口径版本历史（append-only）：谁在什么时候把哪个指标从什么改成了什么。
-- 语义层的核心承诺是"可追溯"，此前只有 YAML 里一个手写的 version 字符串，
-- 改公式既没有 diff 也没有回滚，报告里引用的旧口径无法复现。
CREATE TABLE IF NOT EXISTS metric_versions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_key   TEXT NOT NULL,
    version_seq  INTEGER NOT NULL,
    action       TEXT NOT NULL,        -- create / update / rollback
    before_json  TEXT,
    after_json   TEXT,
    content_hash TEXT,
    actor        TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metric_versions_key ON metric_versions(metric_key);

CREATE TRIGGER IF NOT EXISTS metric_versions_no_delete
BEFORE DELETE ON metric_versions
BEGIN
    SELECT RAISE(ABORT, 'metric_versions 为 append-only：禁止删除口径历史');
END;

CREATE TRIGGER IF NOT EXISTS metric_versions_no_update
BEFORE UPDATE ON metric_versions
BEGIN
    SELECT RAISE(ABORT, 'metric_versions 为 append-only：禁止修改口径历史');
END;

-- 口径确认（HITL 前置门）：LLM 猜出来的口径必须先由人确认才允许拉数/归因。
-- 旧实现把"确认"放在前端内存里、且只看一个客户端自报的 confirm_metric 字符串 ——
-- 既不落库（刷新即失、别人看不到、无审计），又能被一个真值参数绕过门。
-- 现在：确认是一条**记录**，执行时按记录里的 spec 逐字执行，且用掉即置 confirmed。
CREATE TABLE IF NOT EXISTS metric_confirmations (
    id           TEXT PRIMARY KEY,
    question     TEXT,
    metric       TEXT NOT NULL,
    metric_name  TEXT,
    dims_json    TEXT,
    filters_json TEXT,
    time_grain   TEXT,
    method       TEXT,                  -- 提出该口径的方式：llm（系统猜的）
    status       TEXT NOT NULL DEFAULT 'pending',   -- pending / confirmed / dismissed
    actor        TEXT,
    created_at   TEXT NOT NULL,
    decided_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_confirm_status ON metric_confirmations(status);

-- 会话记忆持久化（跨重启存活 / 多 worker 共享同一 DB 文件时一致）。
-- 此前会话记忆是**纯进程内 dict**：重启即丢、多 worker 各自一份（下钻记忆分裂）。
CREATE TABLE IF NOT EXISTS session_memory (
    key        TEXT PRIMARY KEY,
    data_json  TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_memory_time ON session_memory(updated_at);

-- 限速计数持久化（同上：多 worker 共享同一 DB 文件时，限速才真正是"全局"的）
CREATE TABLE IF NOT EXISTS rate_limit (
    key        TEXT PRIMARY KEY,
    hits_json  TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rate_limit_time ON rate_limit(updated_at);

-- 登录会话（动态 token）：把"真实登录"做成可运营能力，
-- 取代仅靠静态 SQLPA_API_TOKENS（token 与角色绑死在环境变量里、无法登出）。
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    username   TEXT NOT NULL,
    role       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(username);

-- LLM 调用**明细**（append-only）：每次真实 LLM 调用一行。
-- 审计表只记"每次查询的合计"，看不到"单次调用有多慢、哪个模型贵"；而延迟分位
-- （p50/p95）必须靠明细行才能算出来。只追加、不更新，与审计同级的可观测性资产。
CREATE TABLE IF NOT EXISTS llm_calls (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,
    model             TEXT,
    prompt_tokens     INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens      INTEGER DEFAULT 0,
    cost              REAL DEFAULT 0,
    latency_ms        REAL DEFAULT 0,
    ok                INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_time ON llm_calls(created_at);

-- 编排 trace（append-only）：把一次多 Agent 分析的**完整事件流水**结构化落库，
-- 使"过程可看"升级为"过程可审计、可重放"。此前事件只经 SSE 推给前端，刷新即丢，
-- 事后无法复现"当时每个 Agent 说了什么"。
CREATE TABLE IF NOT EXISTS analysis_traces (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id  TEXT,
    username     TEXT,
    question     TEXT,
    events_json  TEXT NOT NULL,
    final_json   TEXT,
    ok           INTEGER,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traces_aid ON analysis_traces(analysis_id);
CREATE INDEX IF NOT EXISTS idx_traces_time ON analysis_traces(created_at);

-- 主动异常巡检快照：定时脚本把一次巡检结果整批落库，前端只读最新一轮。
-- 明确是"轮询快照"而非流式监控，避免把它说成实时告警。
CREATE TABLE IF NOT EXISTS watch_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at       TEXT NOT NULL,
    item_count   INTEGER NOT NULL DEFAULT 0,
    alert_count  INTEGER NOT NULL DEFAULT 0,
    items_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watch_time ON watch_snapshots(run_at);
"""


def _journal_mode() -> str:
    """SQLite journal 模式：`SQLPA_SQLITE_JOURNAL_MODE`（默认 WAL）。

    WAL（Write-Ahead Logging）让**读不阻塞写、写不阻塞读**：此前默认的 rollback
    journal 下，一个进程在写就会把整库锁住，多 worker 共享同一 `data/app.db` 时
    并发请求会直接 `database is locked`。WAL 是"多 worker 部署"的前提。
    个别文件系统（网络盘/某些容器卷）不支持 WAL，可用该环境变量改回 `DELETE`。
    """
    v = (os.environ.get("SQLPA_SQLITE_JOURNAL_MODE") or "WAL").strip().upper()
    return v or "WAL"


def _busy_timeout_ms() -> int:
    """写锁等待毫秒数：`SQLPA_SQLITE_BUSY_TIMEOUT_MS`（默认 5000）。"""
    try:
        v = int(os.environ.get("SQLPA_SQLITE_BUSY_TIMEOUT_MS") or 5000)
    except ValueError:
        v = 5000
    return v if v >= 0 else 5000


# ---------------- 存储后端（可配置 / 如实标注） ----------------
# 目前**只有 SQLite 一种实现**（WAL + busy_timeout + 共享同一 DB 文件即多 worker 就绪）。
# 与其摆一层跑不通的 Postgres/Redis "假抽象"，不如把"当前只支持 SQLite"显式化：
# 配置成未实现的后端时**立即报错**，而不是静默按 SQLite 跑（静默会掩盖部署错误）。
_SUPPORTED_BACKENDS: Tuple[str, ...] = ("sqlite",)


def resolve_backend(env: Optional[str] = None) -> str:
    """解析存储后端：`SQLPA_STORAGE_BACKEND`（默认 sqlite）。

    未实现的后端 → 抛 ValueError（fail fast）。多 worker / "多租户"共享存储的正确姿势是
    **让所有进程指向同一个 SQLite 文件**（WAL + busy_timeout 已就绪），而不是换后端。
    """
    v = (env if env is not None else os.environ.get("SQLPA_STORAGE_BACKEND") or "").strip().lower()
    if not v:
        return "sqlite"
    if v not in _SUPPORTED_BACKENDS:
        raise ValueError(
            f"SQLPA_STORAGE_BACKEND={v!r} 尚未实现；当前仅支持 {list(_SUPPORTED_BACKENDS)}。"
            "多 worker 请共享同一 SQLite 文件（WAL 已启用），本仓库不提供 Postgres 实现。")
    return v


def backend_info() -> dict:
    """当前存储后端**部署事实**（供运维/治理面板核对，不猜测）。"""
    info = {
        "backend": resolve_backend(),
        "supported_backends": list(_SUPPORTED_BACKENDS),
        "db_path": str(_DB_PATH),
        "journal_mode_requested": _journal_mode(),
        "busy_timeout_ms": _busy_timeout_ms(),
        "multiworker_ready": True,
        "multiworker_note": "多 worker 需共享同一 SQLite 文件；跨机部署不支持（未实现 Postgres）。",
    }
    try:
        with _conn() as c:
            info["journal_mode"] = str(c.execute("PRAGMA journal_mode").fetchone()[0]).upper()
    except sqlite3.Error as e:  # noqa: BLE001 —— 探测失败也要给出可读信息
        info["journal_mode"] = "unknown"
        info["error"] = str(e)[:120]
    info["wal"] = info.get("journal_mode") == "WAL"
    return info


_INIT_LOCK = threading.Lock()
_INITIALIZED: set = set()


def _ensure_schema(conn: sqlite3.Connection, db_key: str) -> None:
    """建表 + 迁移**每进程每库只做一次**。

    此前**每条连接**都会跑一遍 `executescript(_SCHEMA)` + 11 条 `PRAGMA table_info`：一个
    请求会开好几条连接（会话/限速/审计/记忆各一），等于每请求重复建表 —— 既是纯浪费，
    也在并发时反复抢写锁。改为进程内一次性初始化（换个库路径仍会重新初始化）。
    """
    if db_key in _INITIALIZED:
        return
    with _INIT_LOCK:
        if db_key in _INITIALIZED:
            return
        conn.executescript(_SCHEMA)
        _migrate(conn)
        _INITIALIZED.add(db_key)


def _conn() -> sqlite3.Connection:
    resolve_backend()          # fail fast：配置了未实现的后端就不该继续按 SQLite 跑
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH), timeout=_busy_timeout_ms() / 1000.0)
    conn.row_factory = sqlite3.Row
    # 多 worker / 并发读写就绪：WAL + busy_timeout。
    # busy_timeout 让并发写**等待**而不是立刻抛 "database is locked"；
    # journal_mode 是**持久属性**（写进库文件头），每条连接设一次是幂等的。
    # pragmatic：独立 try，个别文件系统不支持 WAL 时不能因此让整库不可用。
    try:
        conn.execute(f"PRAGMA journal_mode={_journal_mode()}")
        conn.execute(f"PRAGMA busy_timeout={_busy_timeout_ms()}")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    _ensure_schema(conn, str(_DB_PATH))
    return conn


# 轻量迁移：老库缺列时补齐（SQLite 的 ADD COLUMN 是廉价的元数据操作）
_MIGRATIONS = [
    ("users", "active", "INTEGER DEFAULT 1"),
    ("audit_logs", "llm_calls", "INTEGER DEFAULT 0"),
    ("audit_logs", "total_tokens", "INTEGER DEFAULT 0"),
    ("audit_logs", "cost", "REAL DEFAULT 0"),
    ("audit_logs", "latency_ms", "REAL DEFAULT 0"),
    ("hitl_queue", "owner", "TEXT"),
    ("hitl_queue", "time_spec", "TEXT"),
    ("hitl_queue", "dims_json", "TEXT"),
    # HITL SLA：截止时间 / 超时升级 / 临期催办
    ("hitl_queue", "due_at", "REAL"),
    ("hitl_queue", "escalated", "INTEGER DEFAULT 0"),
    ("hitl_queue", "escalated_at", "TEXT"),
    ("hitl_queue", "reminded_at", "TEXT"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, col, decl in _MIGRATIONS:
        try:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            continue
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                conn.commit()
            except sqlite3.Error:
                pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ================= 用户 =================
# 口令哈希：PBKDF2-HMAC-SHA256 + **每用户随机盐** + 常量时间比较。
# 旧实现是 `sha256(全局固定盐 + 口令)`：同一口令所有人哈希相同（撞库/彩虹表直接命中），
# 且 `==` 比较泄漏时序。格式 `pbkdf2_sha256$<iterations>$<salt>$<hash>`；
# 旧的 64 位 hex 仍可校验（向后兼容），验证成功后由调用方决定是否升级重存。
_PBKDF2_ITERATIONS = 200_000
_LEGACY_GLOBAL_SALT = "sqlpa_salt_2026"      # 仅用于校验历史遗留哈希


def _hash_pwd(pwd: str) -> str:
    """生成新格式口令哈希（随机盐）。"""
    import base64
    import hashlib
    import secrets
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return (f"pbkdf2_sha256${_PBKDF2_ITERATIONS}$"
            f"{base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}")


def _legacy_hash(pwd: str, salt: str = _LEGACY_GLOBAL_SALT) -> str:
    import hashlib
    return hashlib.sha256((salt + pwd).encode()).hexdigest()


def verify_password(pwd: str, stored: str) -> bool:
    """校验口令（常量时间）。兼容旧格式，便于平滑升级。"""
    import base64
    import hashlib
    import hmac
    stored = stored or ""
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _algo, iters, salt_b64, hash_b64 = stored.split("$", 3)
            dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"),
                                     base64.b64decode(salt_b64), int(iters))
            return hmac.compare_digest(base64.b64encode(dk).decode(), hash_b64)
        except Exception:  # noqa: BLE001
            return False
    # 旧格式：全局固定盐的 sha256
    return hmac.compare_digest(_legacy_hash(pwd), stored)


def needs_rehash(stored: str) -> bool:
    """是否为旧格式（应升级为随机盐 PBKDF2）。"""
    return not (stored or "").startswith("pbkdf2_sha256$")


def create_user(username: str, password: str, role: str = "analyst") -> bool:
    try:
        with _conn() as c:
            c.execute("INSERT INTO users(username,password,role,created_at) VALUES(?,?,?,?)",
                      (username, _hash_pwd(password), role, _now()))
        return True
    except sqlite3.IntegrityError:
        return False


def set_password(username: str, password: str) -> bool:
    """重设口令（也用于把旧格式哈希就地升级为随机盐 PBKDF2）。"""
    with _conn() as c:
        cur = c.execute("UPDATE users SET password=? WHERE username=?",
                        (_hash_pwd(password), username))
        return cur.rowcount > 0


def verify_user(username: str, password: str) -> Optional[str]:
    """返回角色名或 None（停用账号/口令错误均拒绝；旧格式哈希顺带透明升级）。"""
    with _conn() as c:
        row = c.execute(
            "SELECT role,password,COALESCE(active,1) AS active FROM users WHERE username=?",
            (username,)).fetchone()
    if not row or not int(row["active"] or 0):
        return None
    if not verify_password(password, row["password"]):
        return None
    if needs_rehash(row["password"]):
        set_password(username, password)      # 透明升级：用户无感
    return row["role"]


def list_users() -> list:
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT username,role,COALESCE(active,1) AS active,created_at "
            "FROM users ORDER BY created_at, username").fetchall()]


def update_user(username: str, role: Optional[str] = None,
                password: Optional[str] = None, active: Optional[bool] = None) -> bool:
    """管理员改账号：角色 / 口令 / 启用状态（只改传入的字段）。

    任一字段变更都同时撤销该用户的全部登录会话：旧 token 不能继续携带旧角色/
    停用前身份访问，必须重新登录。否则会话表里存的是登录时快照，降级/停用/
    重置口令后旧会话仍按原权限生效直到 TTL 过期。
    """
    sets, args = [], []
    if role is not None:
        sets.append("role=?")
        args.append(role)
    if password is not None:
        sets.append("password=?")
        args.append(_hash_pwd(password))
    if active is not None:
        sets.append("active=?")
        args.append(1 if active else 0)
    if not sets:
        return False
    args.append(username)
    with _conn() as c:
        cur = c.execute(f"UPDATE users SET {', '.join(sets)} WHERE username=?", args)
        if cur.rowcount <= 0:
            return False
        c.execute("DELETE FROM sessions WHERE username=?", (username,))
        return True


def delete_user(username: str) -> bool:
    """删除账号并同时撤销其登录会话，避免停用/删除后旧 token 仍可用。"""
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE username=?", (username,))
        cur = c.execute("DELETE FROM users WHERE username=?", (username,))
        return cur.rowcount > 0


def count_active_admins() -> int:
    """仍可登录的 admin 数：删除/降级最后一个管理员前必须检查。"""
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM users "
                        "WHERE role='admin' AND COALESCE(active,1)=1").fetchone()
    return int(row["n"]) if row else 0


def ensure_default_users() -> None:
    """**不再预置任何弱口令账号。**

    旧实现会创建 `admin/admin123` 与 `analyst/analyst123` —— 一旦忘记删除就是公开后门。
    现在只有显式配置 `SQLPA_BOOTSTRAP_ADMIN_PASSWORD`（可配 `SQLPA_BOOTSTRAP_ADMIN_USER`）
    才会创建首个管理员；未配置时什么都不建，并打印提示。
    """
    import os
    pwd = (os.environ.get("SQLPA_BOOTSTRAP_ADMIN_PASSWORD") or "").strip()
    if not pwd:
        print("[安全提示] 未配置 SQLPA_BOOTSTRAP_ADMIN_PASSWORD，未创建任何账号"
              "（不再预置 admin/admin123）。需要账号请显式设置该环境变量或用 create_user()。")
        return
    user = (os.environ.get("SQLPA_BOOTSTRAP_ADMIN_USER") or "admin").strip() or "admin"
    if create_user(user, pwd, role="admin"):
        print(f"[安全提示] 已创建管理员账号 {user}（口令来自环境变量）。")


# ================= 登录会话（动态 token） =================
# 静态 SQLPA_API_TOKENS 的问题：token 与角色写死在环境变量里 —— 改密码要改环境变量、
# 无法登出、无法知道"这个 token 是谁"。这里把登录做成**一条会话记录**：
# username → 由 users 表校验；token 是随机串（可撤销、可过期、可追溯归属人）。
_LOGIN_TTL_DEFAULT = 12 * 3600.0      # 会话默认有效期（12 小时）


def _login_ttl() -> float:
    try:
        v = float(os.environ.get("SQLPA_LOGIN_TTL") or _LOGIN_TTL_DEFAULT)
    except ValueError:
        v = _LOGIN_TTL_DEFAULT
    return v if v > 0 else _LOGIN_TTL_DEFAULT


def create_session(username: str, role: str, ttl_seconds: Optional[float] = None) -> dict:
    """为已通过口令校验的用户签发一条会话记录（含随机 token 与到期时间）。"""
    import secrets
    tok = secrets.token_urlsafe(32)
    now = time.time()
    ttl = float(_login_ttl() if ttl_seconds is None else ttl_seconds)
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))   # 顺手清过期
        c.execute("INSERT INTO sessions(token,username,role,created_at,expires_at) "
                  "VALUES(?,?,?,?,?)", (tok, username, role, _now(), now + ttl))
    return {"token": tok, "username": username, "role": role, "expires_at": now + ttl}


def get_session(token: Optional[str]) -> Optional[dict]:
    """按 token 取有效会话（过期/不存在/用户已停用 → None）。纯读，不在请求热路径上写库。

    角色与启用状态以 users 表当前值为准，不信任会话行里登录时的快照：
    即使某些路径漏掉了会话撤销，被停用/降级的账号也不能继续用旧 token 访问。
    """
    if not token:
        return None
    with _conn() as c:
        row = c.execute(
            "SELECT s.token AS token, s.username AS username, s.expires_at AS expires_at, "
            "       u.role AS role, COALESCE(u.active, 1) AS active "
            "FROM sessions s JOIN users u ON u.username = s.username "
            "WHERE s.token=?", (token,)).fetchone()
    if not row or float(row["expires_at"]) < time.time():
        return None
    if not int(row["active"] or 0):
        return None
    return {"token": row["token"], "username": row["username"],
            "role": row["role"], "expires_at": row["expires_at"]}


def delete_session(token: Optional[str]) -> bool:
    """登出：撤销该 token（此后它既不是会话、也不在任何静态映射里）。"""
    if not token:
        return False
    with _conn() as c:
        return c.execute("DELETE FROM sessions WHERE token=?", (token,)).rowcount > 0


def list_sessions(username: str, current_token: Optional[str] = None) -> List[dict]:
    """列出某用户**未过期**的会话（多设备管理用）。

    刻意不返回 token 明文：只给短指纹 id + 创建/到期时间 + 是否本次会话，
    避免列表接口变成"凭据泄漏面"。按创建时间倒序（最近登录在前）。
    """
    if not username:
        return []
    now = time.time()
    with _conn() as c:
        rows = c.execute(
            "SELECT token, created_at, expires_at FROM sessions "
            "WHERE username=? AND expires_at > ? ORDER BY created_at DESC",
            (username, now)).fetchall()
    return [{"id": hashlib.sha256((r["token"] or "").encode()).hexdigest()[:8],
             "created_at": r["created_at"], "expires_at": r["expires_at"],
             "current": bool(current_token) and r["token"] == current_token}
            for r in rows]


def delete_user_sessions(username: str) -> int:
    """撤销某用户全部会话（「登出所有设备」）；返回撤销条数。"""
    if not username:
        return 0
    with _conn() as c:
        return c.execute("DELETE FROM sessions WHERE username=?", (username,)).rowcount


# ================= 会话记忆 / 限速（持久化） =================
# 这两者此前都是**纯进程内**状态：重启即丢，多 worker 各持一份（下钻记忆分裂、限速形同虚设）。
# 落到 SQLite 后：单 worker 重启可续、多 worker 共享同一 DB 文件时限速与记忆都一致。
def session_load(key: str) -> Optional[dict]:
    with _conn() as c:
        row = c.execute("SELECT data_json FROM session_memory WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    try:
        v = json.loads(row["data_json"])
    except Exception:  # noqa: BLE001
        return None
    return v if isinstance(v, dict) else None


def _session_max_bytes() -> int:
    """单条会话记忆的字节上限：`SQLPA_SESSION_MEMORY_MAX_BYTES`（默认 65536）。"""
    try:
        v = int(os.environ.get("SQLPA_SESSION_MEMORY_MAX_BYTES") or 65536)
    except ValueError:
        v = 65536
    return v if v > 0 else 65536


def _json_size(obj) -> int:
    return len(json.dumps(obj if obj is not None else {}, ensure_ascii=False))


def compact_session_payload(data: Optional[dict], max_bytes: Optional[int] = None) -> dict:
    """把会话记忆压到字节上限内 —— 长会话不得让 `session_memory` 单行无限膨胀。

    压缩是**确定性**的（不调 LLM），按"先丢最不关键"的顺序：
      1) 历史类列表（drill_history/history）只留最近 1 条；
      2) 丢弃辅助字段（att_change_pct / dims）；
      3) 保底只留续钻最小集（metric / time_spec）；连最小集都超限 → 空记忆。
    未超限时**原样返回**、不做任何改写（避免无谓变更与版本抖动）。
    """
    cap = _session_max_bytes() if max_bytes is None else int(max_bytes)
    out = dict(data or {})
    if _json_size(out) <= cap:
        return out
    for k in ("drill_history", "history"):
        if isinstance(out.get(k), list) and len(out[k]) > 1:
            out[k] = out[k][-1:]
    if _json_size(out) <= cap:
        return out
    for k in ("att_change_pct", "dims"):
        out.pop(k, None)
        if _json_size(out) <= cap:
            return out
    minimal = {k: out[k] for k in ("metric", "time_spec") if k in out}
    return minimal if _json_size(minimal) <= cap else {}


def session_save(key: str, data: dict, ttl_seconds: float = 3600.0) -> None:
    """写回会话记忆（先压到字节上限，再按 TTL 顺带清理老记录，避免这张表无限增长）。"""
    now = time.time()
    payload = compact_session_payload(data)
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO session_memory(key,data_json,updated_at) VALUES(?,?,?)",
                  (key, json.dumps(payload, ensure_ascii=False), now))
        c.execute("DELETE FROM session_memory WHERE updated_at < ?",
                  (now - max(0.0, float(ttl_seconds)),))


def rate_load(key: str) -> List[float]:
    with _conn() as c:
        row = c.execute("SELECT hits_json FROM rate_limit WHERE key=?", (key,)).fetchone()
    if not row:
        return []
    try:
        v = json.loads(row["hits_json"])
    except Exception:  # noqa: BLE001
        return []
    return [float(x) for x in v] if isinstance(v, list) else []


def rate_save(key: str, hits: List[float], window_seconds: float = 60.0) -> None:
    now = time.time()
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO rate_limit(key,hits_json,updated_at) VALUES(?,?,?)",
                  (key, json.dumps([float(h) for h in hits]), now))
        c.execute("DELETE FROM rate_limit WHERE updated_at < ?",
                  (now - max(0.0, float(window_seconds)),))


# ================= 审计 =================
def insert_audit(rec: dict) -> None:
    rec.setdefault("created_at", _now())
    rec.setdefault("query_id", uuid.uuid4().hex[:12])
    with _conn() as c:
        c.execute("""INSERT INTO audit_logs
            (query_id,username,user_role,user_input,matched_metric,generated_sql,
             is_success,execute_cost_ms,result_rows,reject_reason,mode,certified,
             llm_calls,total_tokens,cost,latency_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rec.get("query_id"), rec.get("username", ""), rec.get("user_role", ""),
             rec.get("user_input", ""), rec.get("matched_metric", ""),
             rec.get("generated_sql", ""), int(rec.get("is_success", 0)),
             rec.get("execute_cost_ms", 0.0), rec.get("result_rows", 0),
             rec.get("reject_reason", ""), rec.get("mode", "metric"),
             int(rec.get("certified", 0)),
             int(rec.get("llm_calls", 0) or 0), int(rec.get("total_tokens", 0) or 0),
             float(rec.get("cost", 0.0) or 0.0), float(rec.get("latency_ms", 0.0) or 0.0),
             rec["created_at"]))


def list_audit(username: Optional[str] = None, limit: int = 100, offset: int = 0) -> list:
    """按时间倒序列审计（分页）。审计的**权威读取入口**：/api/audit 走这里。"""
    sql = "SELECT * FROM audit_logs"
    args: list = []
    if username:
        sql += " WHERE username=?"
        args.append(username)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, int(limit)), max(0, int(offset))])
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def count_audit(username: Optional[str] = None) -> int:
    sql = "SELECT COUNT(*) AS n FROM audit_logs"
    args: list = []
    if username:
        sql += " WHERE username=?"
        args.append(username)
    with _conn() as c:
        return int(c.execute(sql, args).fetchone()["n"])


# ================= 指标口径版本 =================
def insert_metric_version(metric_key: str, action: str, before: Optional[dict],
                          after: Optional[dict], content_hash: str = "",
                          actor: str = "") -> int:
    """追加一条指标口径版本记录（append-only），返回 version_seq。"""
    key = (metric_key or "").strip()
    with _conn() as c:
        row = c.execute("SELECT COALESCE(MAX(version_seq), 0) AS n FROM metric_versions "
                        "WHERE metric_key=?", (key,)).fetchone()
        seq = int(row["n"]) + 1
        c.execute("""INSERT INTO metric_versions
            (metric_key,version_seq,action,before_json,after_json,content_hash,actor,created_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (key, seq, action,
             json.dumps(before, ensure_ascii=False) if before else None,
             json.dumps(after, ensure_ascii=False) if after else None,
             content_hash, actor, _now()))
        return seq


def list_metric_versions(metric_key: Optional[str] = None, limit: int = 50) -> list:
    sql = "SELECT * FROM metric_versions"
    args: list = []
    if metric_key:
        sql += " WHERE metric_key=?"
        args.append(metric_key)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def get_metric_version(metric_key: str, version_seq: int) -> Optional[dict]:
    with _conn() as c:
        row = c.execute("SELECT * FROM metric_versions WHERE metric_key=? AND version_seq=?",
                        (metric_key, int(version_seq))).fetchone()
    return dict(row) if row else None


# ================= 口径确认（HITL 前置门） =================
def insert_confirmation(question: str, metric: str, metric_name: str = "",
                        dims: Optional[list] = None, filters: Optional[list] = None,
                        time_grain: Optional[str] = None, method: str = "llm",
                        actor: str = "") -> str:
    """登记一条待确认口径，返回 its id（客户端凭 id 确认，不再自报指标名）。"""
    cid = uuid.uuid4().hex[:12]
    with _conn() as c:
        c.execute("""INSERT INTO metric_confirmations
            (id,question,metric,metric_name,dims_json,filters_json,time_grain,method,
             status,actor,created_at)
            VALUES(?,?,?,?,?,?,?,?, 'pending', ?,?)""",
            (cid, question, metric, metric_name,
             json.dumps(list(dims or []), ensure_ascii=False),
             json.dumps([[t, v] for t, v in (filters or [])], ensure_ascii=False),
             time_grain or "", method, actor, _now()))
    return cid


def get_confirmation(cid: str) -> Optional[dict]:
    with _conn() as c:
        row = c.execute("SELECT * FROM metric_confirmations WHERE id=?", (cid,)).fetchone()
    if not row:
        return None
    rec = dict(row)
    try:
        rec["dims"] = json.loads(rec.get("dims_json") or "[]")
        rec["filters"] = [tuple(x) for x in json.loads(rec.get("filters_json") or "[]")]
    except Exception:  # noqa: BLE001
        rec["dims"], rec["filters"] = [], []
    return rec


def list_confirmations(status: Optional[str] = None, limit: int = 50) -> list:
    sql = "SELECT * FROM metric_confirmations"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with _conn() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    for r in rows:
        try:
            r["dims"] = json.loads(r.get("dims_json") or "[]")
            r["filters"] = [tuple(x) for x in json.loads(r.get("filters_json") or "[]")]
        except Exception:  # noqa: BLE001
            r["dims"], r["filters"] = [], []
    return rows


def decide_confirmation(cid: str, status: str, actor: str = "") -> bool:
    """置 confirmed / dismissed（原子更新；已处理过的不再改）。"""
    if status not in ("confirmed", "dismissed", "pending"):
        return False
    with _conn() as c:
        cur = c.execute("UPDATE metric_confirmations SET status=?, actor=?, decided_at=? "
                        "WHERE id=? AND status='pending'", (status, actor, _now(), cid))
        return cur.rowcount > 0


# ================= HITL =================
# 工单 SLA：登记即带截止时间（due_at），超期由 sweep 置 escalated 并升级。
_OPEN_HITL_STATUSES = ("pending", "in_progress", "fixed", "reopened")


def sla_hours() -> float:
    """工单 SLA 时长（小时），`SQLPA_HITL_SLA_HOURS`（默认 24）。"""
    try:
        v = float(os.environ.get("SQLPA_HITL_SLA_HOURS") or 24)
    except ValueError:
        v = 24.0
    return v if v > 0 else 24.0


def insert_hitl(rec: dict) -> None:
    rec.setdefault("created_at", _now())
    # 登记即确定截止时间：没有 due_at，"超时升级"就无从判定
    due_at = rec.get("due_at")
    if due_at is None:
        due_at = time.time() + sla_hours() * 3600
    with _conn() as c:
        c.execute("""INSERT OR IGNORE INTO hitl_queue
            (record_id,username,user_input,matched_metric,owner,generated_sql,
             reject_reason,time_spec,dims_json,status,due_at,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rec.get("record_id"), rec.get("username", ""), rec.get("user_input", ""),
             rec.get("matched_metric", ""), rec.get("owner", ""),
             rec.get("generated_sql", ""), rec.get("reject_reason", ""),
             rec.get("time_spec", ""), json.dumps(rec.get("dims") or [], ensure_ascii=False),
             rec.get("status", "pending"), float(due_at), rec["created_at"]))


def hitl_get(record_id: str) -> Optional[dict]:
    with _conn() as c:
        row = c.execute("SELECT * FROM hitl_queue WHERE record_id=?", (record_id,)).fetchone()
    if not row:
        return None
    rec = dict(row)
    try:
        rec["dims"] = json.loads(rec.get("dims_json") or "[]")
    except Exception:  # noqa: BLE001
        rec["dims"] = []
    return rec


def hitl_find_open(matched_metric: str, time_spec: str = "") -> Optional[dict]:
    """幂等键：同一(指标, 时间窗)若已有未关闭工单，则返回它而不是再开一张。

    旧实现每次分析都新 uuid → 同一异常反复告警，人工队列被刷屏。
    """
    open_status = ("pending", "in_progress", "fixed", "reopened")
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM hitl_queue WHERE matched_metric=? AND "
            f"COALESCE(time_spec,'')=? AND status IN {open_status} "
            "ORDER BY id DESC LIMIT 1", (matched_metric, time_spec or "")).fetchone()
    return dict(row) if row else None


def hitl_set_status(record_id: str, status: str, actor: str = "", note: str = "") -> bool:
    """状态流转（写历史 + 原子更新；工单不存在返回 False）。"""
    with _conn() as c:
        row = c.execute("SELECT status FROM hitl_queue WHERE record_id=?",
                        (record_id,)).fetchone()
        if not row:
            return False
        old = row["status"]
        c.execute("UPDATE hitl_queue SET status=?, decided_by=?, decided_at=? WHERE record_id=?",
                  (status, actor, _now(), record_id))
        c.execute("""INSERT INTO hitl_history(record_id,from_status,to_status,actor,note,created_at)
                     VALUES(?,?,?,?,?,?)""", (record_id, old, status, actor, note, _now()))
        return True


def hitl_history(record_id: str) -> list:
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM hitl_history WHERE record_id=? ORDER BY id", (record_id,)).fetchall()]


def list_hitl(status: str = "pending", limit: int = 50) -> list:
    sql = "SELECT * FROM hitl_queue"
    args: list = []
    if status and status != "all":
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with _conn() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    for r in rows:
        try:
            r["dims"] = json.loads(r.get("dims_json") or "[]")
        except Exception:  # noqa: BLE001
            r["dims"] = []
    return rows


def _hitl_rows_with_dims(rows) -> list:
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["dims"] = json.loads(d.get("dims_json") or "[]")
        except Exception:  # noqa: BLE001
            d["dims"] = []
        out.append(d)
    return out


def hitl_due(now_ts: Optional[float] = None,
             statuses: tuple = _OPEN_HITL_STATUSES) -> list:
    """已超 SLA 但**尚未升级**的未闭环工单（sweep 的升级候选）。"""
    ts = time.time() if now_ts is None else float(now_ts)
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM hitl_queue WHERE status IN {tuple(statuses)} "
            "AND due_at IS NOT NULL AND due_at < ? AND COALESCE(escalated,0)=0 "
            "ORDER BY due_at", (ts,)).fetchall()
    return _hitl_rows_with_dims(rows)


def hitl_soon_due(within_seconds: float, now_ts: Optional[float] = None,
                  statuses: tuple = _OPEN_HITL_STATUSES) -> list:
    """临期工单（due_at 落在 [now, now+window) 内且未催办过）——催办候选。"""
    ts = time.time() if now_ts is None else float(now_ts)
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM hitl_queue WHERE status IN {tuple(statuses)} "
            "AND due_at IS NOT NULL AND due_at >= ? AND due_at < ? "
            "AND COALESCE(escalated,0)=0 AND reminded_at IS NULL ORDER BY due_at",
            (ts, ts + float(within_seconds))).fetchall()
    return _hitl_rows_with_dims(rows)


def hitl_mark_escalated(record_id: str, actor: str = "system:sla", note: str = "") -> bool:
    """置为"已升级"并写一条流转历史（from=to=当前状态，表示"状态未变但已升级"）。"""
    with _conn() as c:
        row = c.execute("SELECT status FROM hitl_queue WHERE record_id=?",
                        (record_id,)).fetchone()
        if not row:
            return False
        now = _now()
        c.execute("UPDATE hitl_queue SET escalated=1, escalated_at=? WHERE record_id=?",
                  (now, record_id))
        c.execute("""INSERT INTO hitl_history(record_id,from_status,to_status,actor,note,created_at)
                     VALUES(?,?,?,?,?,?)""",
                  (record_id, row["status"], row["status"], actor,
                   note or "超时升级：已超过 SLA 截止时间仍未闭环", now))
        return True


def hitl_mark_reminded(record_id: str, actor: str = "system:sla", note: str = "") -> bool:
    """置为"已催办"并写历史（幂等：同一工单只催办一次）。"""
    with _conn() as c:
        row = c.execute("SELECT status FROM hitl_queue WHERE record_id=?",
                        (record_id,)).fetchone()
        if not row:
            return False
        now = _now()
        c.execute("UPDATE hitl_queue SET reminded_at=? WHERE record_id=?", (now, record_id))
        c.execute("""INSERT INTO hitl_history(record_id,from_status,to_status,actor,note,created_at)
                     VALUES(?,?,?,?,?,?)""",
                  (record_id, row["status"], row["status"], actor,
                   note or "临期催办：接近 SLA 截止时间，请尽快处理", now))
        return True


def list_hitl_escalated(limit: int = 50) -> list:
    """已升级且仍未闭环的工单（`/api/hitl/escalations` 的数据来源）。"""
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM hitl_queue WHERE COALESCE(escalated,0)=1 "
            f"AND status IN {_OPEN_HITL_STATUSES} "
            "ORDER BY escalated_at DESC, id DESC LIMIT ?",
            (max(1, int(limit)),)).fetchall()
    return _hitl_rows_with_dims(rows)


# ================= 反馈 =================
def insert_feedback(query_id: str, username: str, user_input: str,
                    generated_sql: str, rating: int, comment: str = "") -> None:
    with _conn() as c:
        c.execute("""INSERT INTO feedback
            (query_id,username,user_input,generated_sql,rating,comment,created_at)
            VALUES(?,?,?,?,?,?,?)""",
            (query_id, username, user_input, generated_sql, rating, comment, _now()))


def list_feedback(rating: Optional[int] = None, limit: int = 100) -> list:
    sql = "SELECT * FROM feedback"
    args = []
    if rating is not None:
        sql += " WHERE rating=?"
        args.append(rating)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def export_badcases(path: str) -> int:
    """把点踩的坏例导出为 JSONL，可作为评测集补充。"""
    bad = list_feedback(rating=-1)
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        import json
        for r in bad:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += 1
    return n


# 评测集（evaluation/business_questions.jsonl）的字段契约。导出端点只给**空壳模板**：
# q 是问题原文（字段映射，不是判分真值），expect/metric/dims/note 属于 gold，必须人工标注。
EVAL_CASE_SCHEMA = ("q", "expect", "metric", "dims", "note")


def badcases_as_jsonl(rating: int = -1, limit: int = 500) -> Tuple[str, int]:
    """把反馈坏例序列化为 **JSONL 文本**（不落盘），供 API 以附件流返回。

    与 `export_badcases(path)` 的区别（后者保留给脚本/离线使用）：
      - 不写服务器文件：端点不接受任何路径参数，消除路径穿越与服务端残留文件；
      - 每行显式带 `needs_annotation=True` 与 `eval_schema_hint` —— 这是**待标注候选集**，
        不是可直接执行的评测集。feedback 行没有 gold（expect/metric/dims），系统绝不推断，
        否则就是把「用户点踩」伪装成「已标注真值」，评测数字会失真。
      - 人工补齐 eval_schema_hint 的 gold 字段后，才能并入 business_questions.jsonl 跑回归。
    """
    rows = list_feedback(rating=rating, limit=max(1, min(int(limit), 500)))
    lines = []
    for r in rows:
        rec = dict(r)
        rec["needs_annotation"] = True
        rec["eval_schema_hint"] = {
            "q": r.get("user_input") or "",   # 问题原文：字段映射，非 gold
            "expect": None,                   # gold：需人工标注（semantic/unsafe/...）
            "metric": None,                   # gold：需人工标注（已登记指标 key 或 None）
            "dims": None,                    # gold：需人工标注（维度列表）
            "note": None,
        }
        lines.append(json.dumps(rec, ensure_ascii=False))
    return ("\n".join(lines) + ("\n" if lines else "")), len(rows)


# ---- 坏例标注（人工 gold）----
# 用户点踩只说明"这条回答不好"，不说明正确答案是什么。gold 必须由人填，
# 且只接受评测集已在用的 expect 取值域；metric/dims 的登记校验在 API 层做
# （`sqlpa.business.annotation.validate_gold`），库层只负责存取与序列化。
ANNOTATION_EXPECTS = ("semantic", "reject", "out_of_scope")


def annotation_queue(limit: int = 200) -> list:
    """未标注的坏例（rating=-1 且无标注）：admin 标注队列的数据源。"""
    lim = max(1, min(int(limit), 500))
    with _conn() as c:
        rows = c.execute(
            "SELECT f.* FROM feedback f LEFT JOIN feedback_annotations a "
            "ON a.feedback_id=f.id WHERE f.rating=-1 AND a.id IS NULL "
            "ORDER BY f.created_at DESC, f.id DESC LIMIT ?", (lim,)).fetchall()
    return [dict(r) for r in rows]


def list_annotations(limit: int = 200) -> list:
    """已标注坏例（含原反馈上下文），按最近标注时间倒序。"""
    lim = max(1, min(int(limit), 500))
    with _conn() as c:
        rows = c.execute(
            "SELECT a.*, f.user_input, f.comment AS feedback_comment, "
            "f.generated_sql, f.rating FROM feedback_annotations a "
            "JOIN feedback f ON f.id=a.feedback_id "
            "ORDER BY a.annotated_at DESC, a.id DESC LIMIT ?", (lim,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["dims"] = json.loads(d.pop("dims_json") or "[]")
        except (ValueError, TypeError):
            d["dims"] = []
        out.append(d)
    return out


def upsert_annotation(feedback_id: int, q: str, expect: str, metric: Optional[str],
                      dims: List[str], note: str, annotated_by: str) -> bool:
    """写入或修正一条人工标注；feedback 原行不被改写。"""
    dims_json = json.dumps([str(d) for d in (dims or [])], ensure_ascii=False)
    with _conn() as c:
        if not c.execute("SELECT id FROM feedback WHERE id=?", (feedback_id,)).fetchone():
            return False
        c.execute(
            """INSERT INTO feedback_annotations
               (feedback_id,q,expect,metric,dims_json,note,annotated_by,annotated_at)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(feedback_id) DO UPDATE SET
                 q=excluded.q, expect=excluded.expect, metric=excluded.metric,
                 dims_json=excluded.dims_json, note=excluded.note,
                 annotated_by=excluded.annotated_by, annotated_at=excluded.annotated_at""",
            (int(feedback_id), q, expect, metric, dims_json, note or "",
             annotated_by, _now()))
    return True


def annotated_as_jsonl(limit: int = 500) -> Tuple[str, int]:
    """把已标注用例序列化为 **与 business_questions.jsonl 同构** 的 JSONL（不落盘）。

    每行只输出评测契约字段（q/expect/metric/dims/note），不带 needs_annotation 等
    导出期标记 —— 这是可直接并入评测集的**人工标注**结果，不是待标注候选集。
    并入动作仍由离线脚本 `tools/merge_annotations.py` 显式完成（去重 dry-run）。
    """
    lines = []
    for r in list_annotations(limit=limit):
        rec = {"q": r.get("q") or "", "expect": r.get("expect"),
               "metric": r.get("metric"), "dims": r.get("dims") or []}
        if r.get("note"):
            rec["note"] = r["note"]
        lines.append(json.dumps(rec, ensure_ascii=False))
    return ("\n".join(lines) + ("\n" if lines else "")), len(lines)


# ================= 收藏 =================
def add_favorite(username: str, title: str, user_input: str, generated_sql: str) -> None:
    with _conn() as c:
        c.execute("INSERT INTO favorites(username,title,user_input,generated_sql,created_at) VALUES(?,?,?,?,?)",
                  (username, title, user_input, generated_sql, _now()))


def list_favorites(username: str) -> list:
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM favorites WHERE username=? ORDER BY created_at DESC", (username,)).fetchall()]


def delete_favorite(fav_id: int, username: str) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM favorites WHERE id=? AND username=?", (fav_id, username))
        return cur.rowcount > 0


# ================= LLM 调用明细（成本 / 延迟面板数据源） =================
def insert_llm_call(rec: dict) -> None:
    """追加一条 LLM 调用明细（一次调用一行）。"""
    rec.setdefault("created_at", _now())
    with _conn() as c:
        c.execute("""INSERT INTO llm_calls
            (created_at,model,prompt_tokens,completion_tokens,total_tokens,cost,latency_ms,ok)
            VALUES(?,?,?,?,?,?,?,?)""",
            (rec["created_at"], rec.get("model", ""),
             int(rec.get("prompt_tokens", 0) or 0), int(rec.get("completion_tokens", 0) or 0),
             int(rec.get("total_tokens", 0) or 0), float(rec.get("cost", 0.0) or 0.0),
             float(rec.get("latency_ms", 0.0) or 0.0), int(rec.get("ok", 1) or 0)))


def _percentile(sorted_vals: List[float], q: float) -> float:
    """线性插值分位（numpy 默认口径）：p95 这类指标必须确定性、可复现。"""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = q * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return float(sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac)


def llm_usage_summary(days: int = 7) -> dict:
    """近 `days` 天 LLM 成本/延迟汇总：调用数、prompt/completion token、成本、p50/p95。

    单次调用延迟分位是**明细行**才能算出的量；按模型分组便于回答"哪个模型贵/慢"。
    """
    since = time.strftime("%Y-%m-%d %H:%M:%S",
                          time.localtime(time.time() - max(1, int(days)) * 86400))
    with _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT model,prompt_tokens,completion_tokens,total_tokens,cost,latency_ms,ok "
            "FROM llm_calls WHERE created_at >= ?", (since,)).fetchall()]
    lat = sorted(float(r.get("latency_ms") or 0.0) for r in rows)
    by_model: dict = {}
    for r in rows:
        m = r.get("model") or "(unknown)"
        b = by_model.setdefault(m, {"calls": 0, "total_tokens": 0, "cost": 0.0, "latencies": []})
        b["calls"] += 1
        b["total_tokens"] += int(r.get("total_tokens") or 0)
        b["cost"] += float(r.get("cost") or 0.0)
        b["latencies"].append(float(r.get("latency_ms") or 0.0))
    for m, b in by_model.items():
        lats = sorted(b.pop("latencies"))
        b["cost"] = round(b["cost"], 6)
        b["p50_ms"] = round(_percentile(lats, 0.5), 1)
        b["p95_ms"] = round(_percentile(lats, 0.95), 1)
    return {
        "window_days": max(1, int(days)),
        "calls": len(rows),
        "failed_calls": sum(1 for r in rows if not int(r.get("ok", 1) or 0)),
        "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in rows),
        "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in rows),
        "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
        "cost": round(sum(float(r.get("cost") or 0.0) for r in rows), 6),
        "latency_ms": {"n": len(lat), "p50": round(_percentile(lat, 0.5), 1),
                       "p95": round(_percentile(lat, 0.95), 1),
                       "max": round(lat[-1], 1) if lat else 0.0},
        "by_model": by_model,
    }


# ================= 编排 trace（可审计 / 可重放） =================
def insert_trace(analysis_id: str, question: str, events: list, final: Optional[dict] = None,
                 username: str = "") -> None:
    """落一条分析 trace：完整事件流水 + 最终载荷（JSON 字符串存 TEXT）。"""
    ok = None
    if isinstance(final, dict):
        ok = int(bool(final.get("ok")))
    with _conn() as c:
        c.execute("""INSERT INTO analysis_traces
            (analysis_id,username,question,events_json,final_json,ok,created_at)
            VALUES(?,?,?,?,?,?,?)""",
            (analysis_id, username, question,
             json.dumps(events, ensure_ascii=False),
             json.dumps(final, ensure_ascii=False) if final is not None else None,
             ok, _now()))


def _decode_trace(row) -> dict:
    rec = dict(row)
    try:
        rec["events"] = json.loads(rec.pop("events_json") or "[]")
    except Exception:  # noqa: BLE001
        rec["events"] = []
    try:
        rec["final"] = json.loads(rec.pop("final_json") or "null")
    except Exception:  # noqa: BLE001
        rec["final"] = None
    return rec


# ================= 主动异常巡检快照 ================
def save_watch_snapshot(items: list) -> dict:
    """整批写入一轮巡检快照（items 为 check_subscriptions 的结果）。"""
    run_at = datetime.now().isoformat(timespec="seconds")
    alerts = sum(1 for x in items if x.get("status") == "alert")
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO watch_snapshots(run_at,item_count,alert_count,items_json) VALUES(?,?,?,?)",
            (run_at, len(items), alerts, json.dumps(items, ensure_ascii=False, default=str)))
        sid = cur.lastrowid
    return {"id": sid, "run_at": run_at, "item_count": len(items), "alert_count": alerts}


def latest_watch_snapshot() -> Optional[dict]:
    """取最新一轮巡检快照（含明细）；无快照返回 None。"""
    with _conn() as c:
        row = c.execute("SELECT * FROM watch_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    rec = dict(row)
    try:
        rec["items"] = json.loads(rec.pop("items_json") or "[]")
    except Exception:  # noqa: BLE001
        rec["items"] = []
    return rec


def get_trace(analysis_id: str) -> Optional[dict]:
    """按 analysis_id 取**最近一次** trace（含可重放的事件流水）。"""
    with _conn() as c:
        row = c.execute("SELECT * FROM analysis_traces WHERE analysis_id=? "
                        "ORDER BY id DESC LIMIT 1", (analysis_id,)).fetchone()
    return _decode_trace(row) if row else None


def list_traces(limit: int = 20, username: Optional[str] = None) -> list:
    """最近 N 条 trace 的**摘要**（不含事件流水，避免响应过大）。"""
    sql = "SELECT id,analysis_id,username,question,ok,created_at FROM analysis_traces"
    args: list = []
    if username:
        sql += " WHERE username=?"
        args.append(username)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
