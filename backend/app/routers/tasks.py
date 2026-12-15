"""Employee task list, detail and claim."""

import sqlite3

from fastapi import APIRouter, Depends, Query

from ..db import get_db
from ..errors import bad_request, conflict, forbidden, not_found
from ..security import ensure_business_allowed, get_current_user
from ..serializers import clamp_page_size, page_result, task_detail_payload, task_payload
from ..services import get_asset
from ..timeutil import is_past, now_str

router = APIRouter(prefix="/api/tasks", tags=["任务（员工）"])

CLAIM_STATUSES = {"UNCLAIMED", "CLAIMED", "EXPIRED"}


@router.get("", summary="员工任务列表")
def list_tasks(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    claimStatus: str | None = None,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    if user["role"] == "ADMIN":
        raise forbidden("管理员请使用管理任务接口")
    if user["role"] == "REVIEW":
        return page_result([], page, clamp_page_size(pageSize))
    ensure_business_allowed(user)
    if claimStatus and claimStatus not in CLAIM_STATUSES:
        raise bad_request("claimStatus 取值不合法")
    size = clamp_page_size(pageSize)

    rows = [dict(item) for item in conn.execute("SELECT * FROM tasks ORDER BY published_at DESC, id DESC").fetchall()]
    text = (keyword or "").strip().lower()
    if text:
        rows = [item for item in rows if text in item["title"].lower()]

    def status_of(task: dict) -> str:
        expired = is_past(task["deadline_at"])
        claimed = conn.execute(
            "SELECT 1 FROM claims WHERE task_id = ? AND user_id = ?",
            (str(task["id"]), user["user_id"]),
        ).fetchone()
        if expired:
            return "EXPIRED"
        return "CLAIMED" if claimed else "UNCLAIMED"

    if claimStatus:
        rows = [item for item in rows if status_of(item) == claimStatus]
    else:
        rows = [item for item in rows if not is_past(item["deadline_at"])]

    items = [task_payload(conn, item, user["user_id"]) for item in rows]
    return page_result(items, page, size)


@router.get("/{task_id}", summary="员工任务详情")
def task_detail(
    task_id: str,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    if user["role"] == "REVIEW":
        raise not_found("任务不存在")
    ensure_business_allowed(user)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise not_found("任务不存在")
    task = dict(task)
    asset = get_asset(conn, task["asset_id"], include_deleted=True)
    if asset is None:
        raise not_found("任务活动包不存在")
    return task_detail_payload(conn, task, asset, admin=False, user_id=user["user_id"])


@router.post("/{task_id}/claim", summary="领取任务，成功即完成")
def claim_task(
    task_id: str,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    if user["role"] != "EMPLOYEE":
        raise forbidden("管理员与审核账号不能领取任务")
    ensure_business_allowed(user)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise not_found("任务不存在")
    task = dict(task)
    existing = conn.execute(
        "SELECT * FROM claims WHERE task_id = ? AND user_id = ?",
        (task_id, user["user_id"]),
    ).fetchone()
    if existing is not None:
        return {
            "claimed": True,
            "claimedAt": existing["claimed_at"],
            "completed": True,
            "taskId": task_id,
        }
    if is_past(task["deadline_at"]):
        raise conflict("任务已到领取截止时间", "TASK_EXPIRED")
    claimed_at = now_str()
    conn.execute(
        """
        INSERT INTO claims (task_id, user_id, display_name, phone, store_name, claimed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            task_id,
            user["user_id"],
            user.get("display_name"),
            user.get("phone"),
            user.get("store_name"),
            claimed_at,
        ),
    )
    return {"claimed": True, "claimedAt": claimed_at, "completed": True, "taskId": task_id}
