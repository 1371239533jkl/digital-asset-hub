"""Row to API-shape conversions shared by the routers."""

import json
import sqlite3
from typing import Any, Iterable

from .config import BUCKET
from .timeutil import is_past


def page_result(items: list[Any], page: int, page_size: int) -> dict[str, Any]:
    total = len(items)
    start = (page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def clamp_page_size(page_size: int) -> int:
    return max(1, min(page_size, 100))


def asset_base(asset: dict) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "assetId": asset["asset_id"],
        "name": asset["name"],
        "assetType": asset["asset_type"],
        "categoryCode": asset["category_code"],
        "mimeType": asset["mime_type"],
        "fileSize": asset["file_size"],
        "status": asset["status"],
        "originalFilename": asset["original_filename"],
        "publishedAt": asset["published_at"],
        "taskId": asset["task_id"] or "",
    }
    if asset.get("parent_id"):
        payload["parentId"] = asset["parent_id"]
    return payload


def asset_children(
    conn: sqlite3.Connection,
    asset: dict,
    *,
    admin: bool,
) -> list[dict[str, Any]]:
    if asset["asset_type"] != "ARCHIVE":
        return []
    sql = "SELECT * FROM assets WHERE parent_id = ? AND deleted_at IS NULL"
    params: list[Any] = [asset["asset_id"]]
    if not admin:
        sql += " AND status = 'PUBLISHED'"
    sql += " ORDER BY id ASC"
    return [asset_base(dict(item)) for item in conn.execute(sql, params).fetchall()]


def asset_payload(
    conn: sqlite3.Connection,
    asset: dict,
    *,
    admin: bool,
) -> dict[str, Any]:
    payload = asset_base(asset)
    children = asset_children(conn, asset, admin=admin)
    if asset["asset_type"] == "ARCHIVE":
        payload["children"] = children
        cover = next((child for child in children if child["assetType"] == "IMAGE"), None)
        if cover is None:
            cover = next((child for child in children if child["assetType"] == "VIDEO"), None)
        if cover is not None:
            payload["cover"] = cover
    if admin:
        payload["storageProvider"] = asset.get("storage_provider") or "OSS"
        payload["fileLocator"] = {
            "bucket": asset.get("bucket") or BUCKET,
            "objectKey": asset.get("object_key") or "",
        }
    return payload


def task_payload(conn: sqlite3.Connection, task: dict, user_id: str | None) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT user_id, claimed_at FROM claims WHERE task_id = ?",
        (str(task["id"]),),
    ).fetchall()
    claimed_row = next((item for item in rows if item["user_id"] == user_id), None) if user_id else None
    return {
        "id": str(task["id"]),
        "title": task["title"],
        "content": task["content"],
        "publishedAt": task["published_at"],
        "claimCount": len(rows),
        "claimed": claimed_row is not None,
        "claimedAt": claimed_row["claimed_at"] if claimed_row else None,
        "deadlineAt": task["deadline_at"],
        "expired": is_past(task["deadline_at"]),
    }


def task_detail_payload(
    conn: sqlite3.Connection,
    task: dict,
    asset: dict,
    *,
    admin: bool,
    user_id: str | None,
) -> dict[str, Any]:
    payload = task_payload(conn, task, user_id)
    activity = asset_payload(conn, asset, admin=admin)
    activity["available"] = asset["status"] == "PUBLISHED" and not asset.get("deleted_at")
    payload["activityAsset"] = activity
    return payload


def claim_payload(claim: dict) -> dict[str, Any]:
    return {
        "taskId": claim["task_id"],
        "userId": claim["user_id"],
        "displayName": claim.get("display_name"),
        "phone": claim.get("phone"),
        "storeName": claim.get("store_name"),
        "claimedAt": claim["claimed_at"],
    }


def employee_payload(employee: dict) -> dict[str, Any]:
    return {
        "userId": employee["user_id"],
        "employeeId": employee.get("employee_id"),
        "displayName": employee.get("display_name"),
        "phone": employee.get("phone"),
        "status": employee["status"],
        "mustChangePassword": bool(employee["must_change_password"]),
        "lastLoginAt": employee.get("last_login_at"),
    }


def admin_account_payload(account: dict) -> dict[str, Any]:
    return {
        "userId": account["user_id"],
        "username": account["username"],
        "displayName": account.get("display_name") or "",
        "status": account["status"],
        "createdAt": account["created_at"],
    }


def download_payload(row: dict) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "assetId": row["asset_id"],
        "assetName": row["asset_name"],
        "createdAt": row["created_at"],
        "displayName": row.get("display_name"),
        "requestId": row["request_id"],
        "storageProvider": row.get("storage_provider") or "OSS",
        "storeName": row.get("store_name"),
        "userId": row["user_id"],
    }


def operation_payload(operation: dict) -> dict[str, Any]:
    try:
        locator = json.loads(operation.get("locator_snapshot") or "{}")
    except json.JSONDecodeError:
        locator = {}
    payload: dict[str, Any] = {
        "id": str(operation["id"]),
        "action": operation["action"],
        "afterState": operation["after_state"],
        "beforeState": operation["before_state"],
        "fileLocatorSnapshot": locator,
        "operatedAt": operation["operated_at"],
        "operatorId": operation["operator_id"],
        "operatorSnapshot": operation["operator_snapshot"],
        "requestId": operation["request_id"],
        "result": operation["result"],
        "storageProvider": operation.get("storage_provider") or "OSS",
        "targetType": operation["target_type"],
    }
    if operation.get("target_id"):
        payload["targetId"] = operation["target_id"]
    if operation.get("target_name"):
        payload["targetNameSnapshot"] = operation["target_name"]
    if operation.get("error_code"):
        payload["errorCode"] = operation["error_code"]
    if operation.get("error_message"):
        payload["errorMessage"] = operation["error_message"]
    return payload


def session_payload(session: dict) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(session["id"]),
        "assetType": session["asset_type"],
        "categoryCode": session["category_code"],
        "expiresAt": None,
        "fileSize": session["declared_size"],
        "filename": session["filename"],
        "mimeType": session["mime_type"],
        "purpose": session["purpose"],
        "requestId": session["request_id"],
        "status": session["status"],
        "storageProvider": "OSS",
        "transfer": {
            "url": f"/api/admin/upload-sessions/{session['id']}/content",
            "method": "PUT",
        },
        "uploadMode": "PROXY",
    }
    if session.get("asset_id"):
        payload["assetId"] = session["asset_id"]
    if session.get("task_id"):
        payload["taskId"] = session["task_id"]
    if session.get("error_code"):
        payload["errorCode"] = session["error_code"]
    if session.get("error_message"):
        payload["errorMessage"] = session["error_message"]
    return payload


def batch_preview_item(
    asset_id: str,
    *,
    url: str | None = None,
    thumbnail_url: str | None = None,
    expires_at: str | None = None,
    filename: str | None = None,
    mime_type: str | None = None,
    file_size: int | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    if error_code:
        return {"assetId": asset_id, "error": {"code": error_code, "message": error_message or ""}}
    payload: dict[str, Any] = {
        "assetId": asset_id,
        "url": url,
        "expiresAt": expires_at,
        "filename": filename,
        "mimeType": mime_type,
        "fileSize": file_size,
    }
    if thumbnail_url:
        payload["thumbnailUrl"] = thumbnail_url
    return payload


def unique_keep_order(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
