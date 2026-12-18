"""M7 管理端任务接口：草稿创建/编辑/发布/结束、素材与门店范围、领取明细与统计。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Path, Query
from pydantic import BaseModel, Field

from .. import tasks
from ..auth import require
from ..db import DbConnection, get_db
from ..errors import bad_request, not_found

router = APIRouter(prefix="/api/admin/tasks", tags=["任务管理"])

can_manage = require("task:manage")


class TaskCreateBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field("", max_length=2000)


class TaskUpdateBody(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=100)
    content: str | None = Field(None, max_length=2000)
    deadlineAt: str | None = Field(None, max_length=32)
    storeScope: str | None = Field(None, pattern="^(ALL|SPECIFIC)$")


class TaskAssetsBody(BaseModel):
    assetIds: list[str] = Field(..., min_length=1, max_length=200)


class TaskStoresBody(BaseModel):
    storeCodes: list[str] = Field(..., max_length=200)


TaskId = Path(pattern=r"^TK\d+$")


@router.get("", summary="任务列表（含领取数）")
def list_tasks(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    keyword: str | None = Query(None),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    where = ["1=1"]
    params: list[object] = []
    if status:
        if status not in tasks.TASK_STATUSES:
            raise bad_request(f"任务状态不合法：{status}", "VALIDATION_ERROR")
        where.append("status = ?")
        params.append(status)
    if keyword:
        where.append("title LIKE ?")
        params.append(f"%{keyword.strip()}%")
    total = int(conn.scalar(
        f"SELECT COUNT(*) FROM tasks WHERE {' AND '.join(where)}", params
    ) or 0)
    rows = conn.all(
        f"""
        SELECT * FROM tasks
        WHERE {' AND '.join(where)}
        ORDER BY created_at DESC, task_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, pageSize, (page - 1) * pageSize),
    )
    return {
        "items": [tasks.task_payload(conn, dict(r)) for r in rows],
        "total": total,
        "page": page,
        "pageSize": pageSize,
    }


@router.post("", summary="创建任务草稿")
def create_task(
    body: TaskCreateBody,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    task = tasks.create_task(conn, user, title=body.title, content=body.content)
    return tasks.task_payload(conn, task, include_assets=True)


@router.get("/{taskId}", summary="任务详情（含素材与门店）")
def get_task(
    taskId: str = TaskId,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM tasks WHERE task_id = ?", (taskId,))
    if row is None:
        raise not_found("任务不存在", "TASK_NOT_FOUND")
    return tasks.task_payload(conn, dict(row), include_assets=True)


@router.patch("/{taskId}", summary="编辑任务（标题、说明、截止时间、门店范围）")
def update_task(
    taskId: str = TaskId,
    body: TaskUpdateBody = Body(None),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    tasks.update_task(
        conn, user, taskId,
        title=body.title if body else None,
        content=body.content if body else None,
        deadline_at=body.deadlineAt if body and body.deadlineAt is not None else ...,
        store_scope=body.storeScope if body else None,
    )
    row = conn.one("SELECT * FROM tasks WHERE task_id = ?", (taskId,))
    return tasks.task_payload(conn, dict(row), include_assets=True)


@router.put("/{taskId}/assets", summary="替换任务素材列表（仅草稿）")
def replace_assets(
    taskId: str = TaskId,
    body: TaskAssetsBody = Body(...),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    return tasks.set_task_assets(conn, user, taskId, body.assetIds)


@router.put("/{taskId}/stores", summary="替换任务指定门店列表（仅草稿，范围 SPECIFIC 时有效）")
def replace_stores(
    taskId: str = TaskId,
    body: TaskStoresBody = Body(...),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    return tasks.set_task_stores(conn, user, taskId, body.storeCodes)


@router.post("/{taskId}/publish", summary="发布任务")
def publish_task(
    taskId: str = TaskId,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    task = tasks.publish_task(conn, user, taskId)
    return tasks.task_payload(conn, task, include_assets=True)


@router.post("/{taskId}/end", summary="结束任务")
def end_task(
    taskId: str = TaskId,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    task = tasks.end_task(conn, user, taskId)
    return tasks.task_payload(conn, task, include_assets=True)


@router.get("/{taskId}/claims", summary="任务领取明细")
def list_claims(
    taskId: str = TaskId,
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    return tasks.task_claims(conn, taskId, page=page, page_size=pageSize)


@router.get("/{taskId}/claim-stats", summary="任务按门店领取统计")
def claim_stats(
    taskId: str = TaskId,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    return tasks.task_claim_stats(conn, taskId)


class DeadlineBody(BaseModel):
    deadlineAt: str | None = Field(None, max_length=32)


@router.put("/{taskId}/deadline", summary="设置或取消领取截止时间（兼容路径）", include_in_schema=False)
def set_deadline(
    taskId: str = TaskId,
    body: DeadlineBody = Body(...),
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    tasks.update_task(conn, user, taskId, deadline_at=body.deadlineAt)
    row = conn.one("SELECT * FROM tasks WHERE task_id = ?", (taskId,))
    return tasks.task_payload(conn, dict(row))
