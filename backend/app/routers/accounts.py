"""管理子账号接口：列表、创建、启用/停用（仅系统管理员）。"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Path
from pydantic import BaseModel, Field

from ..auth import require
from ..db import DbConnection, get_db, new_user_id, write_audit
from ..errors import bad_request, conflict, not_found
from ..passwords import hash_password
from ..timeutil import now_str

router = APIRouter(prefix="/api/admin/accounts", tags=["管理子账号"])

can_manage = require("user:manage")

UserIdPath = Path(pattern=r"^.{3,64}$")


class AccountCreateBody(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    displayName: str = Field("", max_length=64)
    password: str = Field(..., min_length=8, max_length=64)


class StatusBody(BaseModel):
    status: str = Field(..., pattern="^(ACTIVE|DISABLED)$")


def _payload(row: dict) -> dict:
    return {
        "userId": row["user_id"],
        "username": row["username"],
        "displayName": row["display_name"] or row["username"],
        "roleCode": row["role_code"],
        "status": row["status"],
        "createdAt": row["created_at"],
        "lastLoginAt": row["last_login_at"],
    }


@router.get("", summary="管理子账号列表")
def list_accounts(
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    rows = conn.all(
        "SELECT * FROM users WHERE role_code != 'STAFF' AND role_code != 'EMPLOYEE' ORDER BY created_at DESC, user_id"
    )
    return {"items": [_payload(dict(r)) for r in rows]}


@router.post("", summary="创建管理子账号")
def create_account(
    body: AccountCreateBody,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    if conn.one("SELECT user_id FROM users WHERE username = ?", (body.username,)):
        raise conflict("用户名已存在", "USERNAME_TAKEN")
    uid = new_user_id(conn)
    password_hash = hash_password(body.password)
    conn.execute(
        """
        INSERT INTO users (user_id, username, display_name, role_code, status,
            password_hash, password_version, must_change_password, failed_attempts, created_at)
        VALUES (?, ?, ?, 'ASSET_ADMIN', 'ACTIVE', ?, 1, 0, 0, ?)
        """,
        (uid, body.username, body.displayName or body.username, password_hash, now_str()),
    )
    write_audit(
        conn, action="ACCOUNT_CREATE", operator=user, target_type="USER", target_id=uid,
        detail={"username": body.username}, result="SUCCESS", error_code=None,
    )
    row = conn.one("SELECT * FROM users WHERE user_id = ?", (uid,))
    return _payload(dict(row))


@router.put("/{userId}/status", summary="启用或停用管理子账号")
def set_status(
    userId: str = UserIdPath,
    body: StatusBody = Body(...),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM users WHERE user_id = ?", (UserId := userId,))
    if row is None:
        raise not_found("账号不存在", "USER_NOT_FOUND")
    if row["role_code"] not in ("ASSET_ADMIN", "SYS_ADMIN"):
        raise bad_request("只能管理管理员账号", "WRONG_ROLE")
    conn.execute(
        "UPDATE users SET status = ? WHERE user_id = ?", (body.status, UserId)
    )
    if body.status == "DISABLED":
        conn.execute("DELETE FROM file_tickets WHERE user_id = ?", (UserId,))
    write_audit(
        conn, action="ACCOUNT_STATUS", operator=user, target_type="USER", target_id=UserId,
        detail={"status": body.status}, result="SUCCESS", error_code=None,
    )
    row = conn.one("SELECT * FROM users WHERE user_id = ?", (UserId,))
    return _payload(dict(row))
