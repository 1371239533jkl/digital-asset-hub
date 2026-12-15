"""Dashboard aggregates."""

import sqlite3

from fastapi import APIRouter, Depends

from ..db import get_db
from ..security import require_admin
from ..timeutil import now_str

router = APIRouter(prefix="/api/admin", tags=["数据总览"])


@router.get("/dashboard", summary="数据大屏")
def dashboard(
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    counts = [
        {"categoryCode": item["category_code"], "status": item["status"], "count": item["count"]}
        for item in conn.execute(
            """
            SELECT category_code, status, COUNT(*) AS count
            FROM assets
            WHERE deleted_at IS NULL AND parent_id IS NULL
            GROUP BY category_code, status
            ORDER BY category_code ASC, status ASC
            """
        ).fetchall()
    ]
    task_count = conn.execute("SELECT COUNT(*) AS value FROM tasks").fetchone()["value"]
    claim_rows = conn.execute("SELECT COUNT(*) AS total, COUNT(DISTINCT user_id) AS people FROM claims").fetchone()
    download_count = conn.execute("SELECT COUNT(*) AS value FROM download_logs").fetchone()["value"]
    employee_count = conn.execute(
        "SELECT COUNT(*) AS value FROM users WHERE role = 'EMPLOYEE'"
    ).fetchone()["value"]
    return {
        "asOf": now_str(),
        "assetCounts": counts,
        "claimCount": claim_rows["total"],
        "downloadRequestCount": download_count,
        "employeeCount": employee_count,
        "participantCount": claim_rows["people"],
        "taskCount": task_count,
    }
