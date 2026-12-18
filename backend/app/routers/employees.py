"""员工账号接口：列表、详情、启用/停用（素材管理员可查）。"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Path, Query
from pydantic import BaseModel, Field

from ..auth import require
from ..db import DbConnection, get_db, write_audit
from ..errors import bad_request, not_found

router = APIRouter(prefix="/api/admin/employees", tags=["员工账号"])

can_manage = require("user:manage")

UserIdPath = Path(min_length=1, max_length=64)


class StatusBody(BaseModel):
    status: str = Field(..., pattern="^(ACTIVE|DISABLED)$")


def _payload(row: dict) -> dict:
    return {
        "userId": row["user_id"],
        "username": row["username"],
        "displayName": row["display_name"] or row["username"],
        "phone": row["phone"] or "",
        "storeCode": row["store_code"] or "",
        "status": row["status"],
        "mustChangePassword": bool(row["must_change_password"]),
        "createdAt": row["created_at"],
        "lastLoginAt": row["last_login_at"],
    }


@router.get("", summary="员工账号列表")
def list_employees(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    keyword: str | None = Query(None),
    status: str | None = Query(None),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    where = ["role_code = 'STAFF'"]
    params: list[object] = []
    if keyword:
        kw = f"%{keyword.strip()}%"
        where.append("(username LIKE ? OR display_name LIKE ? OR phone LIKE ? OR store_code LIKE ?)")
        params += [kw, kw, kw, kw]
    if status:
        where.append("status = ?")
        params.append(status)
    cond = " AND ".join(where)
    total = int(conn.scalar(f"SELECT COUNT(*) FROM users WHERE {cond}", params) or 0)
    rows = conn.all(
        f"SELECT * FROM users WHERE {cond} ORDER BY created_at DESC, user_id LIMIT ? OFFSET ?",
        (*params, pageSize, (page - 1) * pageSize),
    )
    return {
        "items": [_payload(dict(r)) for r in rows],
        "total": total,
        "page": page,
        "pageSize": pageSize,
    }


@router.get("/{userId}", summary="员工账号详情")
def employee_detail(
    userId: str = UserIdPath,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM users WHERE user_id = ? AND role_code = 'STAFF'", (userId,))
    if row is None:
        raise not_found("员工不存在", "USER_NOT_FOUND")
    return _payload(dict(row))


@router.put("/{userId}/status", summary="启用或停用员工账号")
def set_status(
    userId: str = UserIdPath,
    body: StatusBody = Body(...),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM users WHERE user_id = ?", (userId,))
    if row is None:
        raise not_found("用户不存在", "USER_NOT_FOUND")
    if row["role_code"] not in ("STAFF", "EMPLOYEE"):
        raise bad_request("只能管理员工账号", "WRONG_ROLE")
    conn.execute("UPDATE users SET status = ? WHERE user_id = ?", (body.status, userId))
    if body.status == "DISABLED":
        conn.execute("DELETE FROM file_tickets WHERE user_id = ?", (userId,))
    write_audit(
        conn, action="EMPLOYEE_STATUS", operator=user, target_type="USER", target_id=userId,
        detail={"status": body.status}, result="SUCCESS", error_code=None,
    )
    row = conn.one("SELECT * FROM users WHERE user_id = ?", (userId,))
    return _payload(dict(row))
