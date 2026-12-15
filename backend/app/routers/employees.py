"""Employee accounts: list, detail and enable/disable."""

import sqlite3

from fastapi import APIRouter, Depends, Query

from ..db import add_operation, get_db
from ..errors import bad_request, not_found
from ..schemas import StatusInput
from ..security import require_admin, revoke_tickets
from ..serializers import employee_payload

router = APIRouter(prefix="/api/admin/employees", tags=["员工账号"])


@router.get("", summary="员工基本信息列表")
def list_employees(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    status: str | None = None,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    if status and status not in {"ACTIVE", "DISABLED"}:
        raise bad_request("status 取值不合法")
    size = max(1, min(pageSize, 100))
    sql = "SELECT * FROM users WHERE role = 'EMPLOYEE'"
    params: list = []
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY user_id DESC"
    rows = [dict(item) for item in conn.execute(sql, params).fetchall()]
    text = (keyword or "").strip().lower()
    if text:
        rows = [
            item
            for item in rows
            if any(
                text in (str(item.get(field) or "")).lower()
                for field in ("user_id", "employee_id", "display_name", "phone", "store_name")
            )
        ]
    items = [employee_payload(item) for item in rows]
    start = (page - 1) * size
    return {
        "items": items[start : start + size],
        "total": len(items),
        "page": page,
        "pageSize": size,
    }


@router.get("/{user_id}", summary="员工基本信息详情")
def employee_detail(
    user_id: str,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    row = conn.execute(
        "SELECT * FROM users WHERE user_id = ? AND role = 'EMPLOYEE'",
        (user_id,),
    ).fetchone()
    if row is None:
        raise not_found("员工不存在")
    return employee_payload(dict(row))


@router.put("/{user_id}/status", summary="启用或停用员工")
def set_employee_status(
    user_id: str,
    payload: StatusInput,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    row = conn.execute(
        "SELECT * FROM users WHERE user_id = ? AND role = 'EMPLOYEE'",
        (user_id,),
    ).fetchone()
    if row is None:
        raise not_found("员工不存在")
    employee = dict(row)
    if employee["status"] != payload.status:
        conn.execute(
            "UPDATE users SET status = ? WHERE user_id = ?",
            (payload.status, user_id),
        )
        if payload.status == "DISABLED":
            revoke_tickets(conn, user_id)
        add_operation(
            conn,
            action="ACCOUNT_STATUS",
            operator=admin,
            target_type="EMPLOYEE_ACCOUNT",
            target_id=user_id,
            target_name=employee.get("display_name") or employee.get("employee_id"),
            before_state=employee["status"],
            after_state=payload.status,
        )
        employee["status"] = payload.status
    return employee_payload(employee)
