"""Admin sub-accounts (super admin only)."""

import sqlite3

from fastapi import APIRouter, Depends

from ..db import add_operation, get_db, next_user_id
from ..errors import conflict, not_found
from ..schemas import AdminAccountInput, StatusInput
from ..security import (
    hash_password,
    password_fingerprint,
    require_super_admin,
    revoke_tickets,
)
from ..serializers import admin_account_payload
from ..timeutil import now_str

router = APIRouter(prefix="/api/admin/accounts", tags=["管理子账号"])


@router.get("", summary="查看管理子账号")
def list_accounts(
    admin: dict = Depends(require_super_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    rows = conn.execute(
        "SELECT * FROM users WHERE role = 'ADMIN' AND is_super_admin = 0 AND user_id <> ? ORDER BY id ASC",
        (admin["user_id"],),
    ).fetchall()
    return {"items": [admin_account_payload(dict(item)) for item in rows]}


@router.post("", summary="创建管理子账号")
def create_account(
    payload: AdminAccountInput,
    admin: dict = Depends(require_super_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    username = payload.username.strip()
    duplicate = conn.execute("SELECT 1 FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
    if duplicate:
        raise conflict("该登录账号已存在，请更换账号", "DUPLICATE_USERNAME")
    user_id = next_user_id(conn, "ADMIN", 6)
    password_hash = hash_password(payload.password)
    created_at = now_str()
    conn.execute(
        """
        INSERT INTO users (
            user_id, username, display_name, phone, role, store_id, store_name,
            status, password_hash, password_fingerprint, must_change_password,
            is_super_admin, employee_id, created_at, created_by
        ) VALUES (?, ?, ?, NULL, 'ADMIN', NULL, '总部素材组', 'ACTIVE', ?, ?, 0, 0, NULL, ?, ?)
        """,
        (
            user_id,
            username,
            payload.displayName.strip(),
            password_hash,
            password_fingerprint(password_hash),
            created_at,
            admin["user_id"],
        ),
    )
    add_operation(
        conn,
        action="ACCOUNT_CREATE",
        operator=admin,
        target_type="ADMIN_ACCOUNT",
        target_id=user_id,
        target_name=username,
        after_state="ACTIVE",
    )
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return admin_account_payload(dict(row))


@router.put("/{user_id}/status", summary="启用或停用管理子账号")
def set_account_status(
    user_id: str,
    payload: StatusInput,
    admin: dict = Depends(require_super_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if row is None or row["role"] != "ADMIN" or row["is_super_admin"]:
        raise not_found("账号不存在")
    account = dict(row)
    if account["status"] != payload.status:
        conn.execute("UPDATE users SET status = ? WHERE user_id = ?", (payload.status, user_id))
        if payload.status == "DISABLED":
            revoke_tickets(conn, user_id)
        add_operation(
            conn,
            action="ACCOUNT_STATUS",
            operator=admin,
            target_type="ADMIN_ACCOUNT",
            target_id=user_id,
            target_name=account.get("username"),
            before_state=account["status"],
            after_state=payload.status,
        )
        account["status"] = payload.status
    return admin_account_payload(account)
