"""M1 authentication and authorization.

- Sessions: a random token goes to the client (HttpOnly cookie and/or Bearer
  header); the database keeps only its SHA-256 digest.
- Lockout: ``LOGIN_MAX_FAILURES`` wrong passwords in a row lock the account for
  ``LOGIN_LOCK_MINUTES``.
- RBAC: endpoints declare permission points with :func:`require`; grants live
  in ``role_permissions`` and can be edited at runtime.
- Changing or resetting a password bumps ``password_version``, which revokes
  the user's other sessions and every outstanding file ticket.
- File tickets are short-lived; download / package tickets are single-use.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, NoReturn

from fastapi import Depends, Request, Response

from . import config, context
from .db import DbConnection, get_db, hash_token, random_token, write_audit
from .errors import ApiError, bad_request, forbidden, not_found, unauthorized
from .passwords import check_strength, hash_password, verify_password
from .timeutil import fmt, now, now_str, parse

# ticket kind -> single use?
TICKET_KINDS: dict[str, bool] = {"PREVIEW": False, "DOWNLOAD": True, "PACKAGE": True}
TOUCH_INTERVAL = timedelta(minutes=5)  # how often last_seen_at is refreshed
_HIDDEN_FIELDS = ("id", "password_hash", "failed_attempts", "locked_until")


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password(random_token(12))


def _from_now(*, minutes: int = 0, hours: int = 0) -> str:
    return fmt(now() + timedelta(minutes=minutes, hours=hours))


# ---------------------------------------------------------------- principal


def load_permissions(conn: DbConnection, role_code: str) -> frozenset[str]:
    rows = conn.all("SELECT perm_code FROM role_permissions WHERE role_code = ?", (role_code,))
    return frozenset(str(item["perm_code"]) for item in rows)


def principal(conn: DbConnection, row: dict) -> dict[str, Any]:
    """User row without secrets, plus its effective permission set."""
    user = {key: value for key, value in row.items() if key not in _HIDDEN_FIELDS}
    user["must_change_password"] = bool(user.get("must_change_password"))
    user["permissions"] = load_permissions(conn, user["role_code"])
    return user


def has_permission(user: dict, perm: str) -> bool:
    return perm in user.get("permissions", ())


# ---------------------------------------------------------------- login


def _fail(conn: DbConnection, row: dict | None, identifier: str, reason: str, error: ApiError | None = None) -> NoReturn:
    write_audit(
        conn,
        action="LOGIN",
        operator=row,
        target_type="USER",
        target_id=row["user_id"] if row else None,
        target_name=identifier[:64],
        detail={"reason": reason},
        result="FAILURE",
        error_code=reason,
    )
    conn.commit()  # keep the failure counter and the audit row although the request fails
    raise error or unauthorized("账号或密码错误", "INVALID_CREDENTIALS")


def _create_session(conn: DbConnection, user: dict) -> str:
    token = random_token()
    stamp = now_str()
    conn.execute(
        """
        INSERT INTO sessions (token_hash, user_id, password_version, user_agent, ip, created_at, last_seen_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            hash_token(token),
            user["user_id"],
            int(user["password_version"]),
            context.user_agent.get()[:255],
            context.client_ip.get()[:64],
            stamp,
            stamp,
            _from_now(hours=config.SESSION_TTL_HOURS),
        ),
    )
    return token


def login(conn: DbConnection, identifier: str, password: str) -> tuple[str, dict]:
    """Check credentials (username or phone) and open a session; returns ``(token, principal)``."""
    identifier = (identifier or "").strip()
    row = conn.one(
        "SELECT * FROM users WHERE username = ? OR (phone IS NOT NULL AND phone = ?) ORDER BY id LIMIT 1",
        (identifier, identifier),
    )
    if row is None:
        verify_password(password, _dummy_hash())  # same cost as a real check, no user enumeration by timing
        _fail(conn, None, identifier, "USER_NOT_FOUND")
    if row["status"] != "ACTIVE":
        _fail(conn, row, identifier, "ACCOUNT_DISABLED", forbidden("账号已停用，请联系管理员", "ACCOUNT_DISABLED"))
    locked_until = parse(row["locked_until"])
    if locked_until and locked_until > now():
        minutes = int((locked_until - now()).total_seconds() // 60) + 1
        _fail(conn, row, identifier, "ACCOUNT_LOCKED", ApiError(423, "ACCOUNT_LOCKED", f"密码错误次数过多，请 {minutes} 分钟后再试"))
    if not verify_password(password, row["password_hash"]):
        failures = int(row["failed_attempts"] or 0) + 1
        if failures >= config.LOGIN_MAX_FAILURES:
            conn.execute(
                "UPDATE users SET failed_attempts = 0, locked_until = ? WHERE user_id = ?",
                (_from_now(minutes=config.LOGIN_LOCK_MINUTES), row["user_id"]),
            )
            message = f"密码连续错误 {failures} 次，账号已锁定 {config.LOGIN_LOCK_MINUTES} 分钟"
            _fail(conn, row, identifier, "ACCOUNT_LOCKED", ApiError(423, "ACCOUNT_LOCKED", message))
        conn.execute("UPDATE users SET failed_attempts = ? WHERE user_id = ?", (failures, row["user_id"]))
        _fail(conn, row, identifier, "BAD_PASSWORD")

    stamp = now_str()
    conn.execute(
        "UPDATE users SET failed_attempts = 0, locked_until = NULL, last_login_at = ? WHERE user_id = ?",
        (stamp, row["user_id"]),
    )
    purge_expired(conn)
    token = _create_session(conn, row)
    write_audit(conn, action="LOGIN", operator=row, target_type="USER", target_id=row["user_id"], target_name=row["username"])
    row["last_login_at"] = stamp
    user = principal(conn, row)
    user["session_hash"] = hash_token(token)
    return token, user


def logout(conn: DbConnection, user: dict) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (user["session_hash"],))
    write_audit(conn, action="LOGOUT", operator=user, target_type="USER", target_id=user["user_id"], target_name=user["username"])


def purge_expired(conn: DbConnection) -> None:
    stamp = now_str()
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (stamp,))
    conn.execute("DELETE FROM file_tickets WHERE expires_at <= ?", (stamp,))


# ---------------------------------------------------------------- sessions


def request_token(request: Request) -> str | None:
    mode = config.AUTH_MODE
    if mode in {"TOKEN", "BOTH"}:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    if mode in {"COOKIE", "BOTH"}:
        return request.cookies.get(config.COOKIE_NAME) or None
    return None


def resolve_session(conn: DbConnection, token: str | None) -> dict | None:
    if not token or len(token) > 128:
        return None
    digest = hash_token(token)
    row = conn.one(
        """
        SELECT u.*, s.last_seen_at AS session_seen_at, s.password_version AS session_version
        FROM sessions s JOIN users u ON u.user_id = s.user_id
        WHERE s.token_hash = ? AND s.expires_at > ?
        """,
        (digest, now_str()),
    )
    if row is None:
        return None
    seen = parse(row.pop("session_seen_at"))
    session_version = int(row.pop("session_version"))
    if row["status"] != "ACTIVE" or session_version != int(row["password_version"]):
        return None
    if seen is None or now() - seen >= TOUCH_INTERVAL:
        conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (now_str(), digest))
    user = principal(conn, row)
    user["session_hash"] = digest
    return user


def revoke_sessions(conn: DbConnection, user_id: str) -> None:
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def set_session_cookie(response: Response, token: str) -> None:
    if config.AUTH_MODE == "TOKEN":
        return
    response.set_cookie(
        config.COOKIE_NAME,
        token,
        max_age=config.SESSION_TTL_HOURS * 3600,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path=config.APP_BASE_PATH or "/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        config.COOKIE_NAME,
        path=config.APP_BASE_PATH or "/",
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
    )


# ---------------------------------------------------------------- dependencies


def _authenticate(request: Request, conn: DbConnection) -> dict:
    cached = getattr(request.state, "user", None)
    if cached is not None:
        return cached
    token = request_token(request)
    user = resolve_session(conn, token)
    if user is None:
        raise unauthorized("登录已失效，请重新登录", "SESSION_EXPIRED") if token else unauthorized()
    request.state.user = user
    return user


def current_user_any(request: Request, conn: DbConnection = Depends(get_db)) -> dict:
    """Signed-in user even while a password change is pending (profile, logout, change password)."""
    return _authenticate(request, conn)


def current_user(request: Request, conn: DbConnection = Depends(get_db)) -> dict:
    user = _authenticate(request, conn)
    if user["must_change_password"]:
        raise forbidden("首次登录需先修改密码", "PASSWORD_CHANGE_REQUIRED")
    return user


def require(*perms: str) -> Callable[..., dict]:
    """Dependency factory: the user must hold every listed permission point."""
    needed = frozenset(perms)

    def dependency(user: dict = Depends(current_user)) -> dict:
        missing = needed - user["permissions"]
        if missing:
            raise forbidden(f"缺少权限：{'、'.join(sorted(missing))}", "PERMISSION_DENIED")
        return user

    return dependency


def require_any(*perms: str) -> Callable[..., dict]:
    """Dependency factory: at least one of the listed permission points."""
    wanted = frozenset(perms)

    def dependency(user: dict = Depends(current_user)) -> dict:
        if not wanted & user["permissions"]:
            raise forbidden(f"缺少权限：{' 或 '.join(sorted(wanted))}", "PERMISSION_DENIED")
        return user

    return dependency


# ---------------------------------------------------------------- passwords


def _set_password(conn: DbConnection, user_id: str, password: str, *, must_change: bool) -> int:
    version = int(conn.scalar("SELECT password_version FROM users WHERE user_id = ?", (user_id,)) or 0) + 1
    conn.execute(
        """
        UPDATE users SET password_hash = ?, password_version = ?, must_change_password = ?,
            failed_attempts = 0, locked_until = NULL
        WHERE user_id = ?
        """,
        (hash_password(password), version, 1 if must_change else 0, user_id),
    )
    conn.execute("DELETE FROM file_tickets WHERE user_id = ?", (user_id,))
    return version


def _check_new_password(password: str) -> None:
    reason = check_strength(password, config.PASSWORD_MIN_LENGTH)
    if reason:
        raise bad_request(reason, "WEAK_PASSWORD")


def change_password(conn: DbConnection, user: dict, old_password: str, new_password: str) -> None:
    """Self-service change: keeps the calling session, revokes every other one."""
    stored = conn.scalar("SELECT password_hash FROM users WHERE user_id = ?", (user["user_id"],))
    if not verify_password(old_password, stored):
        raise bad_request("原密码不正确", "INVALID_OLD_PASSWORD")
    if verify_password(new_password, stored):
        raise bad_request("新密码不能与原密码相同", "PASSWORD_REUSED")
    _check_new_password(new_password)
    version = _set_password(conn, user["user_id"], new_password, must_change=False)
    conn.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash <> ?", (user["user_id"], user["session_hash"]))
    conn.execute("UPDATE sessions SET password_version = ? WHERE token_hash = ?", (version, user["session_hash"]))
    write_audit(conn, action="PASSWORD_CHANGE", operator=user, target_type="USER", target_id=user["user_id"], target_name=user["username"])


def reset_password(conn: DbConnection, operator: dict, user_id: str, new_password: str) -> None:
    """Administrator reset: the user must change it at next login; all sessions end."""
    target = conn.one("SELECT user_id, username FROM users WHERE user_id = ?", (user_id,))
    if target is None:
        raise not_found("账号不存在")
    _check_new_password(new_password)
    _set_password(conn, user_id, new_password, must_change=True)
    revoke_sessions(conn, user_id)
    write_audit(conn, action="PASSWORD_RESET", operator=operator, target_type="USER", target_id=user_id, target_name=target["username"])


def unlock_account(conn: DbConnection, operator: dict, user_id: str) -> None:
    conn.execute("UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE user_id = ?", (user_id,))
    write_audit(conn, action="ACCOUNT_UNLOCK", operator=operator, target_type="USER", target_id=user_id)


# ---------------------------------------------------------------- file tickets


def issue_ticket(
    conn: DbConnection,
    user: dict,
    kind: str,
    *,
    asset_id: str | None = None,
    task_id: str | None = None,
) -> tuple[str, str]:
    """Returns ``(token, expires_at)``; only the token digest is stored."""
    if kind not in TICKET_KINDS:
        raise ValueError(f"unknown ticket kind {kind}")
    ttl = config.PREVIEW_TTL_MINUTES if kind == "PREVIEW" else config.DOWNLOAD_TTL_MINUTES
    token = random_token()
    expires_at = _from_now(minutes=ttl)
    conn.execute(
        """
        INSERT INTO file_tickets (token_hash, kind, asset_id, task_id, user_id, password_version, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (hash_token(token), kind, asset_id, task_id, user["user_id"], int(user["password_version"]), now_str(), expires_at),
    )
    return token, expires_at


def consume_ticket(conn: DbConnection, token: str, kind: str) -> dict:
    """Validate a ticket and return its row with ``owner`` (principal).

    Single-use kinds are burned with a conditional UPDATE and committed at once,
    so two parallel requests can never both pass.
    """
    expired = ApiError(410, "TICKET_EXPIRED", "链接已失效，请重新获取")
    if not token or len(token) > 128 or kind not in TICKET_KINDS:
        raise expired
    digest = hash_token(token)
    ticket = conn.one("SELECT * FROM file_tickets WHERE token_hash = ? AND kind = ?", (digest, kind))
    if ticket is None:
        raise expired
    expires_at = parse(ticket["expires_at"])
    if expires_at is None or expires_at <= now():
        raise expired
    owner = conn.one("SELECT * FROM users WHERE user_id = ?", (ticket["user_id"],))
    if owner is None or owner["status"] != "ACTIVE" or int(owner["password_version"]) != int(ticket["password_version"]):
        raise expired
    if TICKET_KINDS[kind]:
        burned = conn.execute(
            "UPDATE file_tickets SET used_at = ? WHERE token_hash = ? AND used_at IS NULL",
            (now_str(), digest),
        ).rowcount
        if burned != 1:
            raise ApiError(410, "TICKET_USED", "下载链接只能使用一次，请重新获取")
        conn.commit()
    ticket["owner"] = principal(conn, owner)
    return ticket


# ---------------------------------------------------------------- API payloads


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    return fmt(value) if isinstance(value, datetime) else str(value)


def public_user(conn: DbConnection, user: dict) -> dict[str, Any]:
    """The identity the client sees: no secrets, permission points as a sorted list."""
    store_code = user.get("store_code")
    store_name = conn.scalar("SELECT name FROM stores WHERE store_code = ?", (store_code,)) if store_code else None
    role_name = conn.scalar("SELECT name FROM roles WHERE role_code = ?", (user["role_code"],))
    return {
        "userId": user["user_id"],
        "username": user["username"],
        "displayName": user["display_name"],
        "phone": user.get("phone"),
        "role": user["role_code"],
        "roleName": role_name or user["role_code"],
        "storeCode": store_code,
        "storeName": store_name,
        "permissions": sorted(user["permissions"]),
        "mustChangePassword": bool(user.get("must_change_password")),
        "lastLoginAt": _stamp(user.get("last_login_at")),
    }


def login_payload(conn: DbConnection, token: str, user: dict) -> dict[str, Any]:
    expires_at = conn.scalar("SELECT expires_at FROM sessions WHERE token_hash = ?", (user["session_hash"],))
    payload: dict[str, Any] = {"expiresAt": _stamp(expires_at), "user": public_user(conn, user)}
    if config.AUTH_MODE != "COOKIE":  # cookie-only deployments never expose the raw token to scripts
        payload["token"] = token
    return payload
