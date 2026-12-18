"""M8 审计与统计路由：操作日志、下载记录、检测统计、总览大屏。

权限：
- 操作日志全量：audit:read（系统管理员）
- 下载记录全量：audit:read；员工查自己不需要额外权限（由 library 路由处理）
- 统计大屏：stats:read
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from .. import stats
from ..auth import require
from ..db import DbConnection, get_db

router = APIRouter(tags=["审计与统计"])

can_audit = require("audit:read")
can_stats = require("stats:read")


# ---------------------------------------------------------------- dashboard

@router.get("/api/admin/dashboard", summary="总览大屏")
def get_dashboard(
    user: dict = Depends(can_stats),
    conn: DbConnection = Depends(get_db),
):
    return stats.dashboard(conn)


# ---------------------------------------------------------------- operation logs

@router.get("/api/admin/operation-logs", summary="操作日志（全量，系统管理员）")
def list_operation_logs(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=200),
    operatorId: str | None = Query(None),
    action: str | None = Query(None),
    targetType: str | None = Query(None),
    targetId: str | None = Query(None),
    result: str | None = Query(None),
    from_: str | None = Query(None, alias="from"),
    to: str | None = Query(None),
    user: dict = Depends(can_audit),
    conn: DbConnection = Depends(get_db),
):
    return stats.list_operation_logs(
        conn,
        operator_id=operatorId,
        action=action,
        target_type=targetType,
        target_id=targetId,
        result=result,
        from_=from_,
        to=to,
        page=page,
        page_size=pageSize,
    )


# ---------------------------------------------------------------- download logs (admin full view)

@router.get("/api/admin/download-logs", summary="下载记录（全量）")
def list_download_logs(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=200),
    userId: str | None = Query(None),
    assetId: str | None = Query(None),
    taskId: str | None = Query(None),
    storeCode: str | None = Query(None),
    from_: str | None = Query(None, alias="from"),
    to: str | None = Query(None),
    user: dict = Depends(can_audit),
    conn: DbConnection = Depends(get_db),
):
    return stats.list_download_logs(
        conn,
        user_id=userId,
        asset_id=assetId,
        task_id=taskId,
        store_code=storeCode,
        from_=from_,
        to=to,
        page=page,
        page_size=pageSize,
    )


# ---------------------------------------------------------------- detection stats

@router.get("/api/admin/detection-stats", summary="合规与重复检测统计")
def get_detection_stats(
    user: dict = Depends(can_stats),
    conn: DbConnection = Depends(get_db),
):
    return stats.detection_stats(conn)
