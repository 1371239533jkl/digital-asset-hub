"""M7 员工端任务接口：浏览任务、领取、申请下载票据、打包 ZIP。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Response

from .. import library, tasks
from ..auth import require_any
from ..db import DbConnection, get_db
from ..errors import bad_request, forbidden, not_found

router = APIRouter(prefix="/api/tasks", tags=["任务（员工）"])

can_access = require_any("task:claim", "asset:read")
TaskId = Path(pattern=r"^TK\d+$")
AssetId = Path(pattern=r"^AS\d{11}$")


@router.get("", summary="员工任务列表")
def list_tasks(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    keyword: str | None = Query(None),
    claimStatus: str | None = Query(None),
    user: dict = Depends(can_access),
    conn: DbConnection = Depends(get_db),
):
    if claimStatus and claimStatus not in ("CLAIMED", "UNCLAIMED"):
        raise bad_request("claimStatus 只能是 CLAIMED 或 UNCLAIMED", "VALIDATION_ERROR")
    return tasks.list_staff_tasks(
        conn, user,
        page=page, page_size=pageSize,
        keyword=keyword, claim_status=claimStatus,
    )


@router.get("/{taskId}", summary="任务详情（含素材列表）")
def task_detail(
    taskId: str = TaskId,
    user: dict = Depends(can_access),
    conn: DbConnection = Depends(get_db),
):
    return tasks.staff_task_detail(conn, user, taskId)


@router.post("/{taskId}/claim", summary="领取任务")
def claim_task(
    taskId: str = TaskId,
    user: dict = Depends(can_access),
    conn: DbConnection = Depends(get_db),
):
    return tasks.claim_task(conn, user, taskId)


@router.post("/{taskId}/download/{assetId}", summary="申请单个素材下载票据")
def asset_download_ticket(
    taskId: str = TaskId,
    assetId: str = AssetId,
    user: dict = Depends(can_access),
    conn: DbConnection = Depends(get_db),
):
    if not conn.scalar("SELECT 1 FROM claims WHERE task_id = ? AND user_id = ?", (taskId, user["user_id"])):
        raise forbidden("请先领取任务再下载", "NOT_CLAIMED")
    return library.download_ticket(conn, user, assetId, task_id=taskId)


@router.get("/{taskId}/zip", summary="打包下载任务全部素材（ZIP）")
def download_task_zip(
    taskId: str = TaskId,
    user: dict = Depends(can_access),
    conn: DbConnection = Depends(get_db),
):
    if not conn.scalar("SELECT 1 FROM claims WHERE task_id = ? AND user_id = ?", (taskId, user["user_id"])):
        raise forbidden("请先领取任务再下载", "NOT_CLAIMED")
    task = conn.one("SELECT * FROM tasks WHERE task_id = ?", (taskId,))
    if task is None:
        raise not_found("任务不存在", "TASK_NOT_FOUND")
    zip_bytes = tasks.iter_task_zip(conn, taskId)
    safe_title = task["title"].encode("ascii", errors="replace").decode("ascii").replace(" ", "_") or taskId
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_title}.zip"'},
    )
