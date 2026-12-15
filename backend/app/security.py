"""Password hashing, cookie/Bearer sessions and short-lived file tickets."""

import hashlib
import hmac
import secrets
import sqlite3
from typing import Any

from datetime import datetime

from fastapi import Depends, Request, Response

from . import config
from .db import get_db, random_token
from .errors import forbidden, unauthorized
from .timeutil import BEIJING, epoch_in, fmt, now

PBKDF2_ITERATIONS = 210_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algorithm, iterations, salt, expected = stored.split("$", 3)
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations))
    return hmac.compare_digest(digest.hex(), expected)


def password_fingerprint(stored_hash: str) -> str:
    return hashlib.sha256(stored_hash.encode("utf-8")).hexdigest()[:32]


def _request_token(request: Request) -> str | None:
    token = request.cookies.get(config.COOKIE_NAME)
    if token:
        return token
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


def get_current_user(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    token = _request_token(request)
    if not token:
        raise unauthorized()
    row = conn.execute(
        """
        SELECT u.*, s.token AS session_token, s.expires_epoch AS session_expires
        FROM sessions s JOIN users u ON u.user_id = s.user_id
        WHERE s.token = ?
        """,
        (token,),
    ).fetchone()
    if row is None:
        raise unauthorized("登录状态已失效，请重新登录")
    user = dict(row)
    if int(user["session_expires"]) <= int(now().timestamp()):
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        raise unauthorized("登录状态已失效，请重新登录")
    if user["status"] != "ACTIVE":
        raise forbidden("账号已停用", "ACCOUNT_DISABLED")
    if password_fingerprint(user["password_hash"]) != user["password_fingerprint"]:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["user_id"],))
        raise unauthorized("登录状态已失效，请重新登录")
    return user


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "ADMIN":
        raise forbidden()
    return user


def require_super_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "ADMIN" or not user["is_super_admin"]:
        raise forbidden("仅超级管理员可执行该操作")
    return user


def require_employee(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "EMPLOYEE":
        raise forbidden()
    ensure_business_allowed(user)
    return user


def require_business_user(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] == "REVIEW":
        raise forbidden()
    ensure_business_allowed(user)
    return user


def ensure_business_allowed(user: dict) -> None:
    if user["role"] == "EMPLOYEE" and user["must_change_password"]:
        raise forbidden("请先修改初始密码", "PASSWORD_CHANGE_REQUIRED")


def session_expiry_epoch() -> int:
    return epoch_in(config.SESSION_TTL_HOURS * 3600)


def issue_session(conn: sqlite3.Connection, user: dict, response: Response) -> dict[str, Any]:
    token = random_token()
    expires_epoch = session_expiry_epoch()
    conn.execute(
        "INSERT INTO sessions (token, user_id, fingerprint, created_epoch, expires_epoch) VALUES (?, ?, ?, ?, ?)",
        (token, user["user_id"], user["password_fingerprint"], int(now().timestamp()), expires_epoch),
    )
    if config.AUTH_MODE in {"COOKIE", "BOTH"}:
        response.set_cookie(
            config.COOKIE_NAME,
            token,
            max_age=config.SESSION_TTL_HOURS * 3600,
            httponly=True,
            samesite="lax",
            path="/",
        )
    expires_at = fmt(datetime.fromtimestamp(expires_epoch, BEIJING))
    payload: dict[str, Any] = {"mode": "FORMAL", "expiresAt": expires_at, "user": public_user(user)}
    if config.AUTH_MODE in {"TOKEN", "BOTH"}:
        payload["token"] = token
    return payload


def revoke_user(conn: sqlite3.Connection, user_id: str) -> None:
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM tickets WHERE user_id = ?", (user_id,))


def revoke_tickets(conn: sqlite3.Connection, user_id: str) -> None:
    """Disabling keeps sessions (a re-enabled account may use them again) but
    invalidates file tickets, as required by the contract."""
    conn.execute("DELETE FROM tickets WHERE user_id = ?", (user_id,))


def revoke_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def public_user(user: dict) -> dict[str, Any]:
    return {
        "userId": user["user_id"],
        "displayName": user.get("display_name"),
        "phone": user.get("phone"),
        "role": user["role"],
        "storeId": user.get("store_id"),
        "storeName": user.get("store_name"),
        "username": user.get("username"),
        "isSuperAdmin": bool(user.get("is_super_admin")),
        "mustChangePassword": bool(user.get("must_change_password")),
    }


def review_user() -> dict[str, Any]:
    return {
        "userId": "REVIEW",
        "displayName": "审核预览",
        "phone": None,
        "role": "REVIEW",
        "storeId": None,
        "storeName": None,
        "username": config.REVIEW_USERNAME,
        "isSuperAdmin": False,
        "mustChangePassword": False,
    }


def issue_ticket(conn: sqlite3.Connection, kind: str, asset_id: str, user: dict, ttl_minutes: int) -> dict[str, Any]:
    token = random_token(24)
    created = int(now().timestamp())
    expires = created + ttl_minutes * 60
    conn.execute(
        """
        INSERT INTO tickets (token, kind, asset_id, user_id, fingerprint, created_epoch, expires_epoch)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (token, kind, asset_id, user["user_id"], user["password_fingerprint"], created, expires),
    )
    return {"token": token, "expiresAt": fmt(datetime.fromtimestamp(expires, BEIJING))}


def load_ticket(conn: sqlite3.Connection, token: str, kind: str) -> tuple[dict, dict]:
    row = conn.execute(
        """
        SELECT t.*, u.status AS user_status, u.password_fingerprint AS current_fingerprint,
               u.role AS user_role
        FROM tickets t JOIN users u ON u.user_id = t.user_id
        WHERE t.token = ?
        """,
        (token,),
    ).fetchone()
    if row is None or row["kind"] != kind:
        raise unauthorized("文件票据无效或已过期", "FILE_TICKET_INVALID")
    ticket = dict(row)
    if int(ticket["expires_epoch"]) <= int(now().timestamp()):
        conn.execute("DELETE FROM tickets WHERE token = ?", (token,))
        raise unauthorized("文件票据无效或已过期", "FILE_TICKET_INVALID")
    if ticket["user_status"] != "ACTIVE":
        raise forbidden("账号已停用", "ACCOUNT_DISABLED")
    if ticket["fingerprint"] != ticket["current_fingerprint"]:
        raise unauthorized("文件票据无效或已过期", "FILE_TICKET_INVALID")
    user = conn.execute("SELECT * FROM users WHERE user_id = ?", (ticket["user_id"],)).fetchone()
    return ticket, dict(user)
