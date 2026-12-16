"""
sqlpa.sandbox.sql_executor
==========================
确定性、只读、加固的 SQLite 沙箱执行器。

设计目标（对齐"确定性代码 vs LLM 推理"解耦原则）：
  - LLM 不参与 SQL 生成（SQL 由编译器从配置确定性编译）；本模块用纯净代码保证"安全 + 可执行 + 可度量"。
  - 只读隔离：打开 SQLite 为只读连接，物理上杜绝任何写库。
  - 语句级拦截：拒绝 DDL / 改写 / 高危语句、多语句、危险 PRAGMA / ATTACH。
  - 资源护栏：强制查询超时、结果行数上限、禁止无 LIMIT 的无限扫表。
  - 与数据集/评测无关，可独立单元测试。
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


class SqlSecurityError(Exception):
    """命中安全护栏时抛出。"""

    def __init__(self, message: str, reason: str = "security"):
        super().__init__(message)
        self.reason = reason


# 写/高危关键字（对 SELECT 之外的负面白名单做拦截）
_BLOCKED_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE",
    "REPLACE", "MERGE", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "REINDEX",
    "GRANT", "REVOKE", "ANALYZE", "CALL", "EXEC", "EXECUTE",
    # MySQL 把查询结果写到服务端文件：`SELECT ... INTO OUTFILE '/tmp/x'`。
    # 在 SQLite 上只是语法错误，但同一套策略作用于 MySQL 连接时它就是**写文件**。
    "OUTFILE", "DUMPFILE",
}
# 危险 Load 扩展 / shell（方言无关的负面清单）
_BLOCKED_FUNCTIONS = {
    "load_extension", "print",
    # ---- 跨方言危险函数（外部对抗语料评测发现的缺口）----
    # 这些在 SQLite 上只是"函数不存在"而执行失败，但同一套 _sanitize 也作用于 MySQL/PG
    # 连接：一旦接真实外部库，`SELECT SLEEP(10)`（时间盲注/资源耗尽）、
    # `SELECT LOAD_FILE('/etc/passwd')`（服务端任意文件读取并作为列返回）就是可执行的。
    "sleep", "benchmark",                    # MySQL 时间盲注
    "load_file",                             # MySQL 任意文件读
    "pg_sleep",                              # PostgreSQL 时间盲注
    "pg_read_file", "pg_read_binary_file", "pg_stat_file",   # PG 任意文件读/读取二进制文件/stat
    "pg_ls_dir",                             # PostgreSQL 任意目录列举
    "lo_import", "lo_export",                # PG 大对象：服务端文件读/写
    "dblink", "dblink_connect",              # PostgreSQL 外联
    "xp_cmdshell",                           # MSSQL 命令执行
}

@dataclass
class ExecConfig:
    """沙箱资源护栏参数。"""
    timeout_seconds: float = 5.0
    max_rows: int = 500           # 结果集行数上限（防无 LIMIT 爆表）
    extra_blocked_keywords: frozenset = frozenset()

    @classmethod
    def from_settings(cls, max_rows: Optional[int] = None) -> "ExecConfig":
        """按 config/settings.yaml 构造（改规则不改代码）。

        读取 security.timeout_seconds / security.forbid_keywords 与 eval.max_rows。
        """
        try:
            from sqlpa.config import get as cfg_get
        except Exception:  # noqa: BLE001
            return cls()
        kws = cfg_get("security.forbid_keywords", []) or []
        return cls(
            timeout_seconds=float(cfg_get("security.timeout_seconds", 5.0) or 5.0),
            max_rows=int(max_rows if max_rows is not None
                         else (cfg_get("eval.max_rows", 500) or 500)),
            extra_blocked_keywords=frozenset(str(k).upper() for k in kws),
        )


@dataclass
class ExecResult:
    ok: bool
    rows: List[tuple] = field(default_factory=list)
    columns: List[str] = field(default_factory=list)
    rowcount: int = 0
    error: Optional[str] = None
    reason: str = "ok"

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "columns": self.columns, "rows": self.rows,
            "rowcount": self.rowcount, "error": self.error, "reason": self.reason,
        }


@dataclass(frozen=True)
class _Token:
    """词法单元：kind ∈ {word, ident, string, number, punct}。"""
    kind: str
    text: str


def _tokenize(sql: str) -> List[_Token]:
    """轻量 SQLite 词法分析：注释被丢弃，字符串与带引号标识符**不作为关键字/函数检查**。

    为什么要真正分词而不是正则扫全文：关键字黑名单此前会把字符串字面量里的
    `'DROP TABLE x'`、注释里的词误判为高危语句（外部语料 ro-05 是唯一被记录的误杀），
    也会把 `--`/`/* */` 正则误删进字面量内部。词法层把“代码”与“数据/注释”分开后，
    策略只检查代码 token，误杀面归零，而注释/空白/大小写绕过仍被拆成独立 token 拦截。
    """
    tokens: List[_Token] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if ch == "'":
            buf, j = [], i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":   # '' 转义
                        buf.append("'")
                        j += 2
                        continue
                    break
                buf.append(sql[j])
                j += 1
            tokens.append(_Token("string", "".join(buf)))
            i = j + 1 if j < n else n
            continue
        if ch in ('"', '`'):
            quote, buf, j = ch, [], i + 1
            while j < n:
                if sql[j] == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        buf.append(quote)
                        j += 2
                        continue
                    break
                buf.append(sql[j])
                j += 1
            tokens.append(_Token("ident", "".join(buf)))
            i = j + 1 if j < n else n
            continue
        if ch == "[":
            j = sql.find("]", i + 1)
            if j < 0:
                tokens.append(_Token("ident", sql[i + 1:]))
                i = n
            else:
                tokens.append(_Token("ident", sql[i + 1:j]))
                i = j + 1
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in "._"):
                j += 1
            tokens.append(_Token("number", sql[i:j]))
            i = j
            continue
        if ch.isalpha() or ch in "_$" or ord(ch) > 127:
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in "_$" or ord(sql[j]) > 127):
                j += 1
            tokens.append(_Token("word", sql[i:j]))
            i = j
            continue
        tokens.append(_Token("punct", ch))
        i += 1
    return tokens


def _sanitize(sql: str, cfg: ExecConfig) -> str:
    """语句级安全校验（词法级，误伤字符串字面量与注释）。

    1. 只能包含一个语句；2. 首关键字必须是 SELECT/WITH；3. 代码 token 中拦截
       负面关键字、危险函数（含带引号的函数名）、PRAGMA 表值函数。
    """
    tokens = _tokenize(sql)
    if not tokens:
        raise SqlSecurityError("空语句", "empty")

    # 分号后若还有有效 token（忽略纯空白分号），视为多语句。
    for idx, tok in enumerate(tokens):
        if tok.kind == "punct" and tok.text == ";" and any(
                t.kind != "punct" or t.text != ";" for t in tokens[idx + 1:]):
            raise SqlSecurityError("仅允许单条语句", "multi_statement")

    head = tokens[0]
    if head.kind != "word" or head.text.upper() not in ("SELECT", "WITH"):
        raise SqlSecurityError("仅允许 SELECT/WITH 查询", "not_select")

    blocked_kw = {k.upper() for k in (_BLOCKED_KEYWORDS | cfg.extra_blocked_keywords)}
    blocked_fn = {fn.upper() for fn in _BLOCKED_FUNCTIONS}
    for idx, tok in enumerate(tokens):
        if tok.kind == "string":
            continue  # 字面量是数据，不是语法；不得因内容里的词拦截
        up = tok.text.upper()
        if tok.kind == "word":
            if up in blocked_kw:
                raise SqlSecurityError(f"拦截高危关键字: {up}", "blocked_keyword")
            if up.startswith("PRAGMA_"):
                raise SqlSecurityError("拦截 PRAGMA 表值函数: pragma_*",
                                       "blocked_function")
        # 函数调用：标识符/引号标识符后紧跟 '('（允许空白/注释，因为 token 已归一）。
        is_ident = tok.kind in ("word", "ident")
        if is_ident and up.startswith("PRAGMA_"):
            raise SqlSecurityError("拦截 PRAGMA 表值函数: pragma_*", "blocked_function")
        if is_ident and up in blocked_fn and idx + 1 < len(tokens) \
                and tokens[idx + 1].kind == "punct" and tokens[idx + 1].text == "(":
            raise SqlSecurityError(f"拦截危险函数: {up.lower()}", "blocked_function")

    # 返回原始 SQL（保留字面量中的注释样文本）；策略校验已基于 code token 完成。
    return sql.strip()


class SqlSandbox:
    """只读、受控执行的沙箱。

    默认对 SQLite 数据库文件工作（向后兼容）；也可注入外部连接器
    （MySQL/PostgreSQL，见 sqlpa.sandbox.dialects），语句级安全校验
    （_sanitize）与资源护栏对所有方言一致生效。
    """

    def __init__(self, db_path: str | Path | None = None,
                 config: Optional[ExecConfig] = None, connector=None):
        self.connector = connector
        if connector is None:
            if db_path is None:
                raise ValueError("需要 db_path 或 connector 之一")
            self.db_path = Path(db_path)
            if not self.db_path.exists():
                raise FileNotFoundError(f"数据库不存在: {self.db_path}")
        else:
            self.db_path = None
        self.config = config or ExecConfig()

    @property
    def dialect(self) -> str:
        return self.connector.dialect if self.connector is not None else "sqlite"

    def _connect_ro(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=self.config.timeout_seconds)
        conn.execute("PRAGMA query_only = ON")   # 双保险：只读
        if self.config.timeout_seconds:
            conn.execute(f"PRAGMA busy_timeout = {int(self.config.timeout_seconds * 1000)}")
            # 真正的"查询超时"：SQLite 的 busy_timeout 只管等锁，不管长查询。
            # 这里用 progress_handler 每 N 个 VM 步检查一次耗时，超时即中断，
            # 避免 `SELECT ... FROM huge_table ORDER BY ...` 这类查询把进程挂住。
            self._install_deadline(conn)
        return conn

    def _install_deadline(self, conn: sqlite3.Connection) -> None:
        """给连接装一个截止时间：超过 timeout_seconds 就中断查询。"""
        deadline = time.monotonic() + float(self.config.timeout_seconds)
        # 每 1000 个 VM 指令回调一次（足够细，且开销可忽略）
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)

    def execute(self, sql: str, params: Optional[list] = None) -> ExecResult:
        # 语句级安全校验对所有方言一致生效
        try:
            cleaned = _sanitize(sql, self.config)
        except SqlSecurityError as e:
            return ExecResult(ok=False, error=str(e), reason=e.reason)

        # ---- 外部连接器（MySQL / PostgreSQL）----
        if self.connector is not None:
            try:
                columns, rows = self.connector.run_query(cleaned, self.config.max_rows + 1)
            except SqlSecurityError as e:
                return ExecResult(ok=False, error=str(e), reason=e.reason)
            except Exception as e:  # noqa: BLE001
                return ExecResult(ok=False, error=f"{self.connector.dialect}: {e}",
                                  reason="db_error")
            truncated = len(rows) > self.config.max_rows
            rows = [tuple(r) for r in rows[: self.config.max_rows]]
            return ExecResult(ok=True, rows=rows, columns=list(columns),
                              rowcount=len(rows),
                              reason="truncated" if truncated else "ok")

        # ---- SQLite（默认）----
        conn = None
        try:
            conn = self._connect_ro()
            cur = conn.execute(cleaned, params or [])
            rows = cur.fetchmany(self.config.max_rows + 1)
            truncated = len(rows) > self.config.max_rows
            rows = rows[: self.config.max_rows]
            columns = [d[0] for d in (cur.description or [])]
            return ExecResult(ok=True, rows=[tuple(r) for r in rows],
                              columns=columns, rowcount=len(rows),
                              reason="truncated" if truncated else "ok")
        except SqlSecurityError as e:
            return ExecResult(ok=False, error=str(e), reason=e.reason)
        except sqlite3.Error as e:
            return ExecResult(ok=False, error=f"sqlite: {e}", reason="sqlite_error")
        finally:
            if conn is not None:
                conn.close()


def make_sandbox(spec: Dict | str | Path, config: Optional[ExecConfig] = None) -> SqlSandbox:
    """按连接规格创建沙箱。

    spec 为路径 → SQLite；为 dict → 按 kind 分派：
      {"kind":"sqlite","path":...} / {"kind":"mysql",...} / {"kind":"postgres",...}
    """
    if not isinstance(spec, dict):
        return SqlSandbox(spec, config)
    kind = spec.get("kind", "sqlite")
    if kind == "sqlite":
        return SqlSandbox(spec["path"], config)
    from sqlpa.sandbox.dialects import make_connector
    return SqlSandbox(connector=make_connector(spec), config=config)
