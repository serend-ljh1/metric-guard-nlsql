"""apiroutes.auth：登录 / 登出 / 身份查询（`/api/auth/*`）。

为什么要有这一组端点：此前"身份"只有一个静态环境变量 `SQLPA_API_TOKENS="tok:role"` ——
token 与角色写死、无法登出、审计里记不出"这是谁"。有了登录会话后：
  - `users` 表 + PBKDF2 校验 → 签发随机 token（`sessions` 表，含归属人与到期时间）；
  - `deps._resolve_identity` 因此能把**审计关联到具体的人**；
  - 登出即撤销 token。
未配置任何账号时（本地/演示），这组端点也可用（`SQLPA_BOOTSTRAP_ADMIN_PASSWORD` 建号），
但系统在"无凭据"下仍按最小权限默认角色放行，行为与之前完全一致（向后兼容）。
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from .deps import (UserIn, UserUpdateIn, _identify, _rate_limit,
                   _resolve_identity)

router = APIRouter()


class LoginIn(BaseModel):
    """登录入参：用户名 + 口令。"""
    username: str = Field(..., description="用户名（users 表）")
    password: str = Field(..., description="口令")


class RegisterIn(BaseModel):
    """自助注册入参：只能拿到 analyst 角色，admin 仍只能由 bootstrap / admin 建号。"""
    username: str = Field(..., description="用户名（2~32 位字母/数字/点/下划线/连字符）")
    password: str = Field(..., description="口令（≥8 位且同时含字母与数字）")


def _auth_audit(action: str, username: str, role: str) -> None:
    """登录/注册/登出留痕（审计表 append-only；写失败不影响认证本身）。"""
    try:
        from sqlpa.business.audit import AuditRecord, append_audit
        append_audit(AuditRecord(username=username, user_role=role, user_input="",
                                 is_success=action in ("login", "register"), mode="auth",
                                 reject_reason=f"auth {action}"))
    except Exception:  # noqa: BLE001
        pass


# ---- 登录失败锁定（防口令字典爆破）----
# 按**用户名**计数（存在的与不存在的用户名同一口径，避免枚举差异）：
#   连续失败 N 次（默认 5，SQLPA_LOGIN_MAX_FAILS）→ 锁 T 秒（默认 300，SQLPA_LOGIN_LOCK_SECONDS）；
#   成功登录清零；超过窗口的失败记录自动过期。
# 边界：锁状态是**进程内内存**（单 worker 部署足够；多 worker 各算各的，见 docs/limitations.md）。
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILS: Dict[str, List[float]] = {}


def _login_max_fails() -> int:
    try:
        v = int(os.getenv("SQLPA_LOGIN_MAX_FAILS", "5") or 5)
    except ValueError:
        v = 5
    return v if v > 0 else 5


def _login_lock_seconds() -> float:
    try:
        v = float(os.getenv("SQLPA_LOGIN_LOCK_SECONDS", "300") or 300)
    except ValueError:
        v = 300.0
    return v if v > 0 else 300.0


def _login_lock_remaining(username: str) -> int:
    """仍在锁定窗口内则返回剩余秒数（≥1），否则 0。"""
    now = time.time()
    window = _login_lock_seconds()
    with _LOGIN_FAIL_LOCK:
        hits = [t for t in _LOGIN_FAILS.get(username, []) if now - t < window]
        if hits:
            _LOGIN_FAILS[username] = hits
        else:
            _LOGIN_FAILS.pop(username, None)
        if len(hits) < _login_max_fails():
            return 0
        # 锁定时间自窗口内**最后一次失败**起算，期间不计入新失败（解封即可再试）
        return max(1, int(window - (now - hits[-1])) + 1)


def _login_record_fail(username: str) -> None:
    now = time.time()
    window = _login_lock_seconds()
    with _LOGIN_FAIL_LOCK:
        hits = [t for t in _LOGIN_FAILS.get(username, []) if now - t < window]
        hits.append(now)
        _LOGIN_FAILS[username] = hits[-_login_max_fails():]


def _login_clear_fail(username: str) -> None:
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAILS.pop(username, None)


@router.post("/api/auth/login")
def api_auth_login(body: LoginIn):
    """口令校验通过 → 签发会话 token（前端存 localStorage，后续请求带 X-API-Token）。"""
    from sqlpa.business import storage
    username = (body.username or "").strip()
    # 口令尝试限速：避免被脚本拿常见口令字典无限次撞库
    _rate_limit(f"login:{username}", "login")
    wait = _login_lock_remaining(username)
    if wait:
        _auth_audit("login_locked", username, "")
        raise HTTPException(status_code=429,
                            detail=f"连续登录失败次数过多，请 {wait} 秒后再试")
    role = storage.verify_user(username, body.password)
    if not role:
        _login_record_fail(username)
        _auth_audit("login_failed", username, "")
        raise HTTPException(status_code=401, detail="用户名或口令不正确")
    _login_clear_fail(username)
    sess = storage.create_session(username, role)
    _auth_audit("login", username, role)
    return {"ok": True, "token": sess["token"], "username": username,
            "role": role, "expires_at": sess["expires_at"]}


@router.post("/api/auth/register")
def api_auth_register(body: RegisterIn):
    """自助注册：新建 analyst 账号并签发会话。

    刻意不接受 role 字段（pydantic 默认忽略额外字段）：提权只能走 admin 用户管理，
    不能靠注册接口自己写 admin。与 admin 建号共用同一套口令策略与限速。
    """
    from sqlpa.business import storage
    username = (body.username or "").strip()
    _rate_limit(f"register:{username}", "register")
    if not _USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="用户名须为 2~32 位字母/数字/点/下划线/连字符")
    err = _check_password(body.password or "")
    if err:
        raise HTTPException(status_code=400, detail=err)
    if not storage.create_user(username, body.password, role="analyst"):
        raise HTTPException(status_code=400, detail=f"用户名已存在：{username}")
    sess = storage.create_session(username, "analyst")
    _auth_audit("register", username, "analyst")
    return {"ok": True, "token": sess["token"], "username": username,
            "role": "analyst", "expires_at": sess["expires_at"]}


@router.post("/api/auth/logout")
def api_auth_logout(x_api_token: Optional[str] = Header(default=None)):
    """撤销当前会话 token（只对"登录签发的会话"有效；静态 token 无法在此撤销）。"""
    from sqlpa.business import storage
    ident = _resolve_identity(x_api_token, "")
    removed = bool(x_api_token) and ident.get("source") == "session" \
        and storage.delete_session(x_api_token)
    if removed:
        _auth_audit("logout", ident.get("username") or "", ident.get("role") or "")
    return {"ok": True, "logged_out": bool(removed)}


@router.get("/api/auth/sessions")
def api_auth_sessions(x_api_token: Optional[str] = Header(default=None)):
    """当前用户的全部有效会话（多设备管理；不返回 token 明文，current 标记本次）。

    仅登录会话支持；静态 token / 无凭据模式没有"设备会话"概念，返回空列表并说明。
    """
    from sqlpa.business import storage
    ident = _resolve_identity(x_api_token, "")
    if ident.get("source") != "session":
        return {"count": 0, "items": [],
                "note": "静态凭据/无凭据模式不维护多设备会话"}
    items = storage.list_sessions(ident.get("username") or "", current_token=x_api_token)
    return {"count": len(items), "items": items}


@router.delete("/api/auth/sessions")
def api_auth_sessions_revoke_all(x_api_token: Optional[str] = Header(default=None)):
    """登出所有设备：撤销当前用户名下全部会话（含本次）→ 所有旧 token 立即失效。"""
    from sqlpa.business import storage
    ident = _resolve_identity(x_api_token, "")
    if ident.get("source") != "session":
        raise HTTPException(status_code=400, detail="仅登录会话支持登出所有设备")
    revoked = storage.delete_user_sessions(ident.get("username") or "")
    _auth_audit("logout_all", ident.get("username") or "", ident.get("role") or "")
    return {"ok": True, "revoked": revoked}


@router.get("/api/auth/me")
def api_auth_me(x_api_token: Optional[str] = Header(default=None)):
    """当前请求的身份（前端据此显示"登录用户/角色"，并决定是否展示 admin 操作）。"""
    ident = _identify(x_api_token, "")
    return {"username": ident["username"], "role": ident["role"], "source": ident["source"]}


# ================= 用户管理（仅 admin） =================
# 此前建号只有 env bootstrap 或 storage.create_user() 脚本调用，页面上看不到账号、改不了
# 角色、停不了号。这里把管理面接出来；账号是治理资产，所以沿用"admin-only + 审计留痕"。
# 刻意不做：找回口令 / MFA（需外部邮件/IdP 服务，见 docs/limitations.md）；
# 多设备会话管理已由 `/api/auth/sessions`（列表 + 全部登出）与登录失败锁定补齐。

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")
_ROLES = {"admin", "analyst"}


def _admin_ident(x_api_token: Optional[str]) -> Dict[str, str]:
    ident = _identify(x_api_token, "analyst")
    if ident["role"] != "admin":
        raise HTTPException(status_code=403, detail="用户管理需要 admin 权限")
    return ident


def _check_password(pwd: str) -> Optional[str]:
    """最小口令策略：长度 ≥8 且同时含字母与数字（环境 bootstrap 口令不受此约束）。"""
    if len(pwd) < 8:
        return "口令至少 8 位"
    if not re.search(r"[A-Za-z]", pwd) or not re.search(r"\d", pwd):
        return "口令须同时包含字母和数字"
    return None


def _user_audit(ident: Dict[str, str], action: str, username: str) -> None:
    try:
        from sqlpa.business.audit import AuditRecord, append_audit
        append_audit(AuditRecord(
            query_id=f"user:{action}", username=ident["username"],
            user_role="admin", user_input=username, is_success=True,
            mode="auth", certified=True, reject_reason=f"user {action}"))
    except Exception:  # noqa: BLE001
        pass


def _find_user(username: str) -> Dict:
    from sqlpa.business import storage
    for u in storage.list_users():
        if u["username"] == username:
            return u
    raise HTTPException(status_code=404, detail=f"用户不存在：{username}")


@router.get("/api/users")
def api_list_users(x_api_token: Optional[str] = Header(default=None)):
    """账号清单（不含口令哈希）。"""
    _admin_ident(x_api_token)
    from sqlpa.business import storage
    rows = storage.list_users()
    return {"count": len(rows), "items": rows}


@router.post("/api/users")
def api_create_user(body: UserIn, x_api_token: Optional[str] = Header(default=None)):
    """新建账号（仅 admin）。"""
    ident = _admin_ident(x_api_token)
    _rate_limit(ident["caller"], "user_write")
    username = (body.username or "").strip()
    if not _USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="用户名须为 2~32 位字母/数字/点/下划线/连字符")
    if body.role not in _ROLES:
        raise HTTPException(status_code=400, detail="role 仅允许 admin / analyst")
    err = _check_password(body.password or "")
    if err:
        raise HTTPException(status_code=400, detail=err)
    from sqlpa.business import storage
    if not storage.create_user(username, body.password, role=body.role):
        raise HTTPException(status_code=400, detail=f"用户名已存在：{username}")
    _user_audit(ident, "create", username)
    return {"ok": True, "username": username, "role": body.role, "active": 1}


@router.patch("/api/users/{username}")
def api_update_user(username: str, body: UserUpdateIn,
                    x_api_token: Optional[str] = Header(default=None)):
    """改角色 / 重置口令 / 停用；禁止改自己，禁止拿掉最后一个可用 admin。"""
    ident = _admin_ident(x_api_token)
    _rate_limit(ident["caller"], "user_write")
    if ident["username"] == username:
        raise HTTPException(status_code=400, detail="不能修改自己的账号（防止自降级/自停用）")
    if body.role is not None and body.role not in _ROLES:
        raise HTTPException(status_code=400, detail="role 仅允许 admin / analyst")
    if body.password is not None:
        err = _check_password(body.password)
        if err:
            raise HTTPException(status_code=400, detail=err)

    old = _find_user(username)
    from sqlpa.business import storage
    demoted = ((old["role"] == "admin" and body.role not in (None, "admin"))
               or (old["active"] and body.active is False))
    if demoted and storage.count_active_admins() <= 1:
        raise HTTPException(status_code=400, detail="不能降级/停用最后一个可用管理员")

    if not storage.update_user(username, role=body.role,
                                password=body.password, active=body.active):
        raise HTTPException(status_code=400, detail="没有可更新的字段")
    _user_audit(ident, "update", username)
    return {"ok": True, "username": username}


@router.delete("/api/users/{username}")
def api_delete_user(username: str, x_api_token: Optional[str] = Header(default=None)):
    """删除账号并撤销其会话；禁止删自己与最后一个可用 admin。"""
    ident = _admin_ident(x_api_token)
    _rate_limit(ident["caller"], "user_write")
    if ident["username"] == username:
        raise HTTPException(status_code=400, detail="不能删除自己的账号")
    old = _find_user(username)
    from sqlpa.business import storage
    if old["role"] == "admin" and old["active"] and storage.count_active_admins() <= 1:
        raise HTTPException(status_code=400, detail="不能删除最后一个可用管理员")
    storage.delete_user(username)
    _user_audit(ident, "delete", username)
    return {"ok": True, "username": username}
