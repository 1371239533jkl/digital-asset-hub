"""Download and operation logs."""

import sqlite3

from fastapi import APIRouter, Depends, Query

from ..db import get_db
from ..security import require_admin
from ..serializers import (
    clamp_page_size,
    download_payload,
    operation_payload,
    page_result,
)

router = APIRouter(prefix="/api/admin", tags=["日志"])


def _in_range(value: str, start: str | None, end: str | None) -> bool:
    if start and value < start:
        return False
    if end and value >= end:
        return False
    return True


@router.get("/download-logs", summary="下载申请记录")
def download_logs(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    userId: str | None = None,
    assetId: str | None = None,
    storageProvider: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    size = clamp_page_size(pageSize)
    sql = "SELECT * FROM download_logs WHERE 1 = 1"
    params: list = []
    if userId:
        sql += " AND user_id = ?"
        params.append(userId)
    if assetId:
        sql += " AND asset_id = ?"
        params.append(assetId)
    if storageProvider:
        sql += " AND storage_provider = ?"
        params.append(storageProvider)
    if from_:
        sql += " AND created_at >= ?"
        params.append(from_)
    if to:
        sql += " AND created_at < ?"
        params.append(to)
    sql += " ORDER BY created_at DESC, id DESC"
    rows = [dict(item) for item in conn.execute(sql, params).fetchall()]
    items = [download_payload(item) for item in rows]
    return page_result(items, page, size)


@router.get("/operation-logs", summary="操作追溯")
def operation_logs(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    operatorId: str | None = None,
    action: str | None = None,
    targetType: str | None = None,
    targetId: str | None = None,
    storageProvider: str | None = None,
    result: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    size = clamp_page_size(pageSize)
    sql = "SELECT * FROM operations WHERE 1 = 1"
    params: list = []
    if operatorId:
        sql += " AND operator_id = ?"
        params.append(operatorId)
    if action:
        sql += " AND action = ?"
        params.append(action)
    if targetType:
        sql += " AND target_type = ?"
        params.append(targetType)
    if targetId:
        sql += " AND target_id = ?"
        params.append(targetId)
    if storageProvider:
        sql += " AND storage_provider = ?"
        params.append(storageProvider)
    if result:
        sql += " AND result = ?"
        params.append(result)
    if from_:
        sql += " AND operated_at >= ?"
        params.append(from_)
    if to:
        sql += " AND operated_at < ?"
        params.append(to)
    sql += " ORDER BY operated_at DESC, id DESC"
    rows = [dict(item) for item in conn.execute(sql, params).fetchall()]
    items = [operation_payload(item) for item in rows]
    return page_result(items, page, size)
