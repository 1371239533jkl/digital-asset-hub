"""Employee download history.

This is a local extension on top of the published contract (the upstream
service only exposes admin download logs). It returns only the current user's
download requests and joins the asset row for display metadata.
"""

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query

from ..db import get_db
from ..security import ensure_business_allowed, get_current_user
from ..serializers import clamp_page_size, page_result

router = APIRouter(prefix="/api", tags=["下载记录（员工）"])


def _payload(row: dict) -> dict[str, Any]:
    return {
        "id": str(row["log_id"]),
        "assetId": row["asset_id"],
        "assetName": row["asset_name"],
        "filename": row["original_filename"] or row["asset_name"],
        "assetType": row["asset_type"],
        "mimeType": row["mime_type"],
        "fileSize": row["file_size"],
        "taskId": row["task_id"] or "",
        "storageProvider": row["storage_provider"],
        "downloadedAt": row["created_at"],
    }


@router.get("/downloads", summary="当前用户的下载记录")
def my_downloads(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    size = clamp_page_size(pageSize)
    if user["role"] == "REVIEW":
        return page_result([], page, size)
    ensure_business_allowed(user)

    rows = [
        dict(item)
        for item in conn.execute(
            """
            SELECT d.id AS log_id, d.asset_id, d.asset_name, d.request_id,
                   d.storage_provider, d.created_at,
                   a.original_filename, a.asset_type, a.mime_type, a.file_size, a.task_id
            FROM download_logs d
            LEFT JOIN assets a ON a.asset_id = d.asset_id
            WHERE d.user_id = ?
            ORDER BY d.created_at DESC, d.id DESC
            """,
            (user["user_id"],),
        ).fetchall()
    ]

    text = (keyword or "").strip().lower()
    if text:
        rows = [
            item
            for item in rows
            if text in (item["asset_name"] or "").lower()
            or text in (item["original_filename"] or "").lower()
            or text in (item["asset_id"] or "").lower()
        ]

    return page_result([_payload(item) for item in rows], page, size)
