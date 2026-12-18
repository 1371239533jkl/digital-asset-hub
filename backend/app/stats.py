"""M8 审计与统计：操作日志查询、下载记录、检测统计、总览大屏。

权限：
- 操作日志全量查询：``audit:read``（系统管理员）
- 下载记录全量：``audit:read``；员工查自己不需要额外权限
- 统计大屏：``stats:read``
"""

from __future__ import annotations

import logging
from typing import Any

from .db import DbConnection
from .timeutil import now_str

logger = logging.getLogger("assethub.stats")


# ---------------------------------------------------------------- operation logs

def list_operation_logs(
    conn: DbConnection,
    *,
    operator_id: str | None = None,
    action: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    result: str | None = None,
    from_: str | None = None,
    to: str | None = None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    where = ["1=1"]
    params: list[Any] = []
    if operator_id:
        where.append("operator_id = ?")
        params.append(operator_id)
    if action:
        where.append("action = ?")
        params.append(action)
    if target_type:
        where.append("target_type = ?")
        params.append(target_type)
    if target_id:
        where.append("target_id = ?")
        params.append(target_id)
    if result:
        where.append("result = ?")
        params.append(result)
    if from_:
        where.append("created_at >= ?")
        params.append(from_)
    if to:
        where.append("created_at < ?")
        params.append(to)
    cond = " AND ".join(where)
    total = int(conn.scalar(f"SELECT COUNT(*) FROM operation_logs WHERE {cond}", params) or 0)
    rows = conn.all(
        f"""
        SELECT id, request_id, operator_id, operator_name, role_code, action,
               target_type, target_id, target_name, detail, result, error_code, ip, created_at
        FROM operation_logs
        WHERE {cond}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, page_size, (page - 1) * page_size),
    )
    return {
        "total": total,
        "page": page,
        "pageSize": page_size,
        "items": [
            {
                "id": r["id"],
                "requestId": r["request_id"],
                "operatorId": r["operator_id"],
                "operatorName": r["operator_name"],
                "roleCode": r["role_code"],
                "action": r["action"],
                "targetType": r["target_type"],
                "targetId": r["target_id"],
                "targetName": r["target_name"],
                "detail": r["detail"],
                "result": r["result"],
                "errorCode": r["error_code"],
                "ip": r["ip"],
                "createdAt": r["created_at"],
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------- download logs

def list_download_logs(
    conn: DbConnection,
    *,
    user_id: str | None = None,
    asset_id: str | None = None,
    task_id: str | None = None,
    store_code: str | None = None,
    from_: str | None = None,
    to: str | None = None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    where = ["1=1"]
    params: list[Any] = []
    if user_id:
        where.append("user_id = ?")
        params.append(user_id)
    if asset_id:
        where.append("asset_id = ?")
        params.append(asset_id)
    if task_id:
        where.append("task_id = ?")
        params.append(task_id)
    if store_code:
        where.append("store_code = ?")
        params.append(store_code)
    if from_:
        where.append("created_at >= ?")
        params.append(from_)
    if to:
        where.append("created_at < ?")
        params.append(to)
    cond = " AND ".join(where)
    total = int(conn.scalar(f"SELECT COUNT(*) FROM download_logs WHERE {cond}", params) or 0)
    rows = conn.all(
        f"""
        SELECT id, asset_id, asset_name, task_id, user_id, user_name, store_code, ip, user_agent, created_at
        FROM download_logs
        WHERE {cond}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, page_size, (page - 1) * page_size),
    )
    return {
        "total": total,
        "page": page,
        "pageSize": page_size,
        "items": [
            {
                "id": r["id"],
                "assetId": r["asset_id"],
                "assetName": r["asset_name"],
                "taskId": r["task_id"],
                "userId": r["user_id"],
                "userName": r["user_name"],
                "storeCode": r["store_code"],
                "ip": r["ip"],
                "userAgent": r["user_agent"],
                "createdAt": r["created_at"],
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------- detection stats

def detection_stats(conn: DbConnection) -> dict[str, Any]:
    """合规与重复检测统计：命中数、确认违规数、误判数、误判率；重复组确认率与节省空间。"""
    # 合规命中
    hit_total = int(conn.scalar("SELECT COUNT(*) FROM compliance_hits") or 0)
    confirmed = int(conn.scalar("SELECT COUNT(*) FROM compliance_hits WHERE verdict = 'CONFIRMED'") or 0)
    false_positive = int(conn.scalar("SELECT COUNT(*) FROM compliance_hits WHERE verdict = 'FALSE_POSITIVE'") or 0)
    reviewed = confirmed + false_positive
    false_positive_rate = round(false_positive / reviewed, 4) if reviewed > 0 else 0.0

    # 高/中/低 风险素材数
    high = int(conn.scalar("SELECT COUNT(*) FROM compliance_results WHERE level = 'HIGH'") or 0)
    medium = int(conn.scalar("SELECT COUNT(*) FROM compliance_results WHERE level = 'MEDIUM'") or 0)
    low = int(conn.scalar("SELECT COUNT(*) FROM compliance_results WHERE level = 'LOW'") or 0)

    # 重复检测：确认合并（MERGED）vs 忽略（DISMISSED）
    merged = int(conn.scalar("SELECT COUNT(*) FROM duplicate_groups WHERE status = 'MERGED'") or 0)
    dismissed = int(conn.scalar("SELECT COUNT(*) FROM duplicate_groups WHERE status = 'DISMISSED'") or 0)
    pending_dup = int(conn.scalar("SELECT COUNT(*) FROM duplicate_groups WHERE status = 'PENDING'") or 0)
    total_groups = merged + dismissed + pending_dup

    # 节省存储：MERGED 组的副本素材文件大小之和
    saved_bytes = int(conn.scalar(
        """
        SELECT COALESCE(SUM(a.file_size), 0)
        FROM duplicate_members dm
        JOIN assets a ON a.asset_id = dm.asset_id
        JOIN duplicate_groups dg ON dg.id = dm.group_id
        WHERE dg.status = 'MERGED' AND dm.is_keep = 0 AND a.deleted_at IS NULL
        """
    ) or 0)

    confirm_rate = round(merged / total_groups, 4) if total_groups > 0 else 0.0

    return {
        "complianceHits": {
            "total": hit_total,
            "confirmed": confirmed,
            "falsePositive": false_positive,
            "falsePositiveRate": false_positive_rate,
        },
        "riskLevel": {"high": high, "medium": medium, "low": low},
        "duplicateGroups": {
            "total": total_groups,
            "merged": merged,
            "dismissed": dismissed,
            "pending": pending_dup,
            "confirmRate": confirm_rate,
            "savedBytes": saved_bytes,
        },
    }


# ---------------------------------------------------------------- dashboard overview

def dashboard(conn: DbConnection) -> dict[str, Any]:
    """总览大屏：素材分布、近 30 天趋势、门店下载排行、任务领取率、检测统计。"""

    # 素材总量与类型分布
    asset_type_rows = conn.all(
        """
        SELECT asset_type, COUNT(*) AS cnt
        FROM assets
        WHERE deleted_at IS NULL AND parent_id IS NULL
        GROUP BY asset_type
        """
    )
    asset_by_type = {r["asset_type"]: r["cnt"] for r in asset_type_rows}
    asset_total = sum(asset_by_type.values())

    # 素材状态分布
    status_rows = conn.all(
        """
        SELECT status, COUNT(*) AS cnt
        FROM assets
        WHERE deleted_at IS NULL AND parent_id IS NULL
        GROUP BY status
        """
    )
    asset_by_status = {r["status"]: r["cnt"] for r in status_rows}

    # 近 30 天每日入库量
    ingest_rows = conn.all(
        """
        SELECT DATE(created_at) AS day, COUNT(*) AS cnt
        FROM assets
        WHERE deleted_at IS NULL AND parent_id IS NULL
          AND created_at >= DATE('now', '-30 days')
        GROUP BY day
        ORDER BY day ASC
        """
    )
    ingest_trend = [{"day": r["day"], "count": r["cnt"]} for r in ingest_rows]

    # 近 30 天每日下载量
    download_rows = conn.all(
        """
        SELECT DATE(created_at) AS day, COUNT(*) AS cnt
        FROM download_logs
        WHERE created_at >= DATE('now', '-30 days')
        GROUP BY day
        ORDER BY day ASC
        """
    )
    download_trend = [{"day": r["day"], "count": r["cnt"]} for r in download_rows]

    # 门店下载排行（Top 10）
    store_rows = conn.all(
        """
        SELECT store_code, COUNT(*) AS cnt
        FROM download_logs
        WHERE store_code IS NOT NULL AND store_code != ''
        GROUP BY store_code
        ORDER BY cnt DESC
        LIMIT 10
        """
    )
    store_rank = [{"storeCode": r["store_code"], "count": r["cnt"]} for r in store_rows]

    # 任务领取率（已发布任务）
    task_rows = conn.all(
        """
        SELECT t.task_id, t.title, t.store_scope,
               (SELECT COUNT(*) FROM claims c WHERE c.task_id = t.task_id) AS claim_count
        FROM tasks t
        WHERE t.status = 'PUBLISHED'
        ORDER BY t.published_at DESC
        LIMIT 10
        """
    )
    task_claim = [
        {"taskId": r["task_id"], "title": r["title"], "claimCount": r["claim_count"]}
        for r in task_rows
    ]

    # 检测统计
    det = detection_stats(conn)

    # 兼容前端 Dashboard 类型字段
    asset_counts = [
        {"categoryCode": cat, "status": stat, "count": cnt}
        for stat, stat_dict in [
            (s, {r["asset_type"]: r["cnt"] for r in conn.all(
                "SELECT asset_type, COUNT(*) AS cnt FROM assets WHERE deleted_at IS NULL AND parent_id IS NULL AND status = ? GROUP BY asset_type",
                (s,),
            )})
            for s in ("DRAFT", "PUBLISHED", "OFFLINE")
        ]
        for cat, cnt in stat_dict.items()
    ]
    task_total = int(conn.scalar("SELECT COUNT(*) FROM tasks") or 0)
    download_total = int(conn.scalar("SELECT COUNT(*) FROM download_logs") or 0)
    employee_total = int(conn.scalar("SELECT COUNT(*) FROM users WHERE role_code = 'STAFF'") or 0)
    participant_total = int(conn.scalar("SELECT COUNT(DISTINCT user_id) FROM claims") or 0)
    claim_total = int(conn.scalar("SELECT COUNT(*) FROM claims") or 0)

    return {
        "asOf": now_str(),
        # 旧格式字段（前端 Dashboard 类型）
        "assetCounts": asset_counts,
        "taskCount": task_total,
        "downloadRequestCount": download_total,
        "employeeCount": employee_total,
        "participantCount": participant_total,
        "claimCount": claim_total,
        # 新格式字段（M8 大屏）
        "assets": {
            "total": asset_total,
            "byType": asset_by_type,
            "byStatus": asset_by_status,
        },
        "ingestTrend": ingest_trend,
        "downloadTrend": download_trend,
        "storeRank": store_rank,
        "taskClaims": task_claim,
        "detection": det,
    }
