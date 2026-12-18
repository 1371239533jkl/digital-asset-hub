"""M2 确认入库 + M3 素材管理（状态机、编辑、软删除、批量）。

状态机：``DRAFT -> PUBLISHED <-> OFFLINE``；任意状态可软删除（``deleted_at``），
被未结束任务引用的素材禁止删除。文件本体在对象存储，库内只存 ``storage_key``。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from PIL import Image

from . import uploads
from .db import (
    LIKE_ESCAPE,
    DbConnection,
    is_valid_asset_id,
    like_pattern,
    new_asset_id,
    paginate,
    placeholders,
    write_audit,
)
from .errors import ApiError, bad_request, conflict, not_found
from .storage import get_storage, object_key
from .timeutil import fmt, now_str

STATUSES = ("DRAFT", "PUBLISHED", "OFFLINE")
ASSET_TYPES = ("IMAGE", "VIDEO", "ARCHIVE", "DOCUMENT")
RISK_LEVELS = ("NONE", "LOW", "MEDIUM", "HIGH")
MAX_TAGS = 20
MAX_TAG_LENGTH = 20
MAX_BATCH = 100

# 排序只能从这里取，绝不拼接用户输入
SORTS = {
    "createdAt": "a.created_at DESC, a.id DESC",
    "createdAtAsc": "a.created_at ASC, a.id ASC",
    "updatedAt": "a.updated_at DESC, a.id DESC",
    "name": "a.name ASC, a.id ASC",
    "fileSize": "a.file_size DESC, a.id DESC",
}

_SELECT = """
SELECT a.*, u.display_name AS creator_name, u.username AS creator_username, c.name AS category_name
FROM assets a
LEFT JOIN users u ON u.user_id = a.created_by
LEFT JOIN categories c ON c.code = a.category_code
"""


# ---------------------------------------------------------------- serialization


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    return fmt(value) if isinstance(value, datetime) else str(value)


def load_tags(conn: DbConnection, asset_ids: list[str]) -> dict[str, list[str]]:
    tags: dict[str, list[str]] = {asset_id: [] for asset_id in asset_ids}
    if not asset_ids:
        return tags
    rows = conn.all(
        f"SELECT asset_id, tag FROM asset_tags WHERE asset_id IN ({placeholders(len(asset_ids))}) ORDER BY tag",
        asset_ids,
    )
    for row in rows:
        tags.setdefault(row["asset_id"], []).append(row["tag"])
    return tags


def asset_payload(row: dict, tags: list[str]) -> dict[str, Any]:
    return {
        "assetId": row["asset_id"],
        "name": row["name"],
        "description": row["description"],
        "assetType": row["asset_type"],
        "categoryCode": row["category_code"],
        "categoryName": row.get("category_name"),
        "mimeType": row["mime_type"],
        "fileSize": int(row["file_size"]),
        "sha256": row["sha256"],
        "originalFilename": row["original_filename"],
        "width": row.get("width"),
        "height": row.get("height"),
        "durationMs": row.get("duration_ms"),
        "status": row["status"],
        "deleted": row.get("deleted_at") is not None,
        "riskScore": int(row.get("risk_score") or 0),
        "riskLevel": row.get("risk_level") or "NONE",
        "indexStatus": row.get("index_status") or "PENDING",
        "tags": tags,
        "createdBy": {
            "userId": row["created_by"],
            "displayName": row.get("creator_name") or row.get("creator_username"),
        },
        "createdAt": _stamp(row["created_at"]),
        "updatedAt": _stamp(row["updated_at"]),
        "publishedAt": _stamp(row.get("published_at")),
        "deletedAt": _stamp(row.get("deleted_at")),
    }


def _payload_for(conn: DbConnection, asset_id: str) -> dict[str, Any]:
    row = conn.one(f"{_SELECT} WHERE a.asset_id = ?", (asset_id,))
    assert row is not None
    return asset_payload(row, load_tags(conn, [asset_id])[asset_id])


# ---------------------------------------------------------------- validation helpers


def normalize_tags(tags: list[str] | None) -> list[str]:
    result: list[str] = []
    for raw in tags or []:
        tag = " ".join(str(raw).split())
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH or any(ch in tag for ch in ",，;；"):
            raise bad_request(f"标签「{tag[:30]}」不合法：最多 {MAX_TAG_LENGTH} 个字，且不能含逗号或分号", "INVALID_TAG")
        if tag not in result:
            result.append(tag)
    if len(result) > MAX_TAGS:
        raise bad_request(f"标签最多 {MAX_TAGS} 个", "INVALID_TAG")
    return result


def _clean_name(name: str) -> str:
    value = " ".join(name.split())
    if not value:
        raise bad_request("素材名称不能为空", "VALIDATION_ERROR")
    return value


def _check_category(conn: DbConnection, code: str) -> None:
    row = conn.one("SELECT enabled FROM categories WHERE code = ?", (code,))
    if row is None:
        raise bad_request("分类不存在", "CATEGORY_NOT_FOUND")
    if not int(row["enabled"]):
        raise bad_request("该分类已停用，请选择其他分类", "CATEGORY_DISABLED")


def replace_tags(conn: DbConnection, asset_id: str, tags: list[str]) -> None:
    conn.execute("DELETE FROM asset_tags WHERE asset_id = ?", (asset_id,))
    conn.executemany("INSERT OR IGNORE INTO asset_tags (asset_id, tag) VALUES (?, ?)", [(asset_id, t) for t in tags])


def load_asset(conn: DbConnection, asset_id: str, *, include_deleted: bool = False) -> dict:
    row = None
    if is_valid_asset_id(asset_id):
        row = conn.one("SELECT * FROM assets WHERE asset_id = ?", (asset_id,))
    if row is None or (row["deleted_at"] is not None and not include_deleted):
        raise not_found("素材不存在", "ASSET_NOT_FOUND")
    return row


def _image_size(path) -> tuple[int | None, int | None]:
    try:
        with Image.open(path) as image:
            return int(image.width), int(image.height)
    except (OSError, Image.DecompressionBombError):
        return None, None


# ---------------------------------------------------------------- M2 commit


def _confirm_reasons(precheck: dict[str, Any]) -> list[str]:
    reasons = []
    if precheck.get("exactDuplicates"):
        reasons.append(f"库内已有 {len(precheck['exactDuplicates'])} 个完全相同的素材")
    if precheck.get("similarDuplicates"):
        reasons.append(f"发现 {len(precheck['similarDuplicates'])} 个相似素材")
    if precheck.get("riskLevel") == "HIGH" or precheck.get("blocked"):
        reasons.append("内容合规风险为高")
    return reasons


def commit_upload(
    conn: DbConnection,
    user: dict,
    upload_id: str,
    *,
    name: str,
    category_code: str,
    description: str,
    tags: list[str] | None,
    confirmed: bool,
) -> dict[str, Any]:
    """Turn a merged upload into a DRAFT asset. Idempotent per upload."""
    session = uploads.load_session(conn, user, upload_id)
    if session["status"] == "COMMITTED" and session.get("asset_id"):
        return _payload_for(conn, session["asset_id"])
    if session["status"] != "MERGED":
        raise conflict("文件还没有完成合并与校验，不能入库", "UPLOAD_NOT_READY")

    name = _clean_name(name)
    clean_tags = normalize_tags(tags)
    _check_category(conn, category_code)
    precheck = json.loads(session["precheck_json"]) if session.get("precheck_json") else {}
    # 预检快照可能已过期（同一文件的另一份上传先入库了），完全重复按提交时的库内状态重算
    precheck["exactDuplicates"] = uploads.exact_duplicates(conn, session["sha256"])
    reasons = _confirm_reasons(precheck)
    if reasons and not confirmed:
        raise conflict("入库预检需要确认：" + "；".join(reasons), "PRECHECK_CONFIRM_REQUIRED")

    storage = get_storage()
    asset_id = new_asset_id(conn)
    ext = uploads.file_suffix(session["filename"]).lstrip(".")
    key = object_key(asset_id, "original", ext)
    width = height = None
    if session["asset_type"] == "IMAGE":
        with storage.local_copy(session["temp_key"]) as path:
            width, height = _image_size(path)

    stamp = now_str()
    conn.execute(
        """
        INSERT INTO assets (
            asset_id, name, description, asset_type, category_code, mime_type, file_size, sha256,
            storage_key, original_filename, width, height, duration_ms, status, risk_score, risk_level,
            index_status, parent_id, created_by, created_at, updated_at, published_at, deleted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'DRAFT', ?, ?, 'PENDING', NULL, ?, ?, ?, NULL, NULL)
        """,
        (
            asset_id, name, description.strip(), session["asset_type"], category_code, session["mime_type"],
            int(session["size"]), session["sha256"], key, session["filename"], width, height,
            int(precheck.get("riskScore") or 0), precheck.get("riskLevel") or "NONE", user["user_id"], stamp, stamp,
        ),
    )
    replace_tags(conn, asset_id, clean_tags)
    conn.execute(
        "UPDATE upload_sessions SET status = 'COMMITTED', asset_id = ?, updated_at = ? WHERE upload_id = ?",
        (asset_id, stamp, upload_id),
    )
    conn.execute(
        "UPDATE precheck_records SET decision = ?, decided_at = ? WHERE upload_id = ? AND decision = 'PENDING'",
        ("CONFIRMED" if reasons else "ACCEPTED", stamp, upload_id),
    )
    write_audit(
        conn,
        action="ASSET_CREATE",
        operator=user,
        target_type="ASSET",
        target_id=asset_id,
        target_name=name,
        detail={"uploadId": upload_id, "after": "DRAFT", "confirmed": bool(reasons), "reasons": reasons, "precheck": precheck},
    )
    # 文件最后再挪：前面任何一步失败，事务回滚，暂存文件也还在。
    # local_copy 在本地盘给出真实路径、在 S3 给出临时副本，两种驱动都用复制再删暂存
    with storage.local_copy(session["temp_key"]) as staged:
        storage.put_file(key, staged, content_type=session["mime_type"], move=False)
    storage.delete(session["temp_key"])
    # 相似指纹、内容索引和合规检测由路由在请求事务提交之后登记为后台任务（jobs.run_asset_jobs）。
    return _payload_for(conn, asset_id)


# ---------------------------------------------------------------- M3 list / detail


def _day_bounds(value: str | None, field: str) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise bad_request(f"{field} 日期格式应为 YYYY-MM-DD", "VALIDATION_ERROR") from exc


def list_assets(
    conn: DbConnection,
    *,
    page: int,
    page_size: int,
    keyword: str | None = None,
    category_code: str | None = None,
    asset_type: str | None = None,
    status: str | None = None,
    tag: str | None = None,
    created_by: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    risk_level: str | None = None,
    deleted: bool = False,
    sort: str = "createdAt",
) -> dict[str, Any]:
    where = ["a.parent_id IS NULL", "a.deleted_at IS NOT NULL" if deleted else "a.deleted_at IS NULL"]
    params: list[Any] = []
    if keyword and keyword.strip():
        word = keyword.strip()
        pattern = like_pattern(word)
        where.append(
            f"(a.asset_id = ? OR a.name LIKE ? {LIKE_ESCAPE} OR a.description LIKE ? {LIKE_ESCAPE}"
            f" OR a.original_filename LIKE ? {LIKE_ESCAPE}"
            f" OR EXISTS (SELECT 1 FROM asset_tags t WHERE t.asset_id = a.asset_id AND t.tag LIKE ? {LIKE_ESCAPE}))"
        )
        params += [word.upper(), pattern, pattern, pattern, pattern]
    for column, value, allowed in (
        ("a.category_code", category_code, None),
        ("a.asset_type", asset_type, ASSET_TYPES),
        ("a.status", status, STATUSES),
        ("a.risk_level", risk_level, RISK_LEVELS),
        ("a.created_by", created_by, None),
    ):
        if not value:
            continue
        if allowed and value not in allowed:
            raise bad_request(f"筛选值不合法：{value}", "VALIDATION_ERROR")
        where.append(f"{column} = ?")
        params.append(value)
    if tag and tag.strip():
        where.append("EXISTS (SELECT 1 FROM asset_tags t WHERE t.asset_id = a.asset_id AND t.tag = ?)")
        params.append(tag.strip())
    start = _day_bounds(date_from, "dateFrom")
    end = _day_bounds(date_to, "dateTo")
    if start:
        where.append("a.created_at >= ?")
        params.append(f"{start} 00:00:00")
    if end:
        where.append("a.created_at < ?")
        params.append(f"{(date.fromisoformat(end) + timedelta(days=1)).isoformat()} 00:00:00")
    if sort not in SORTS:
        raise bad_request(f"不支持的排序方式：{sort}", "VALIDATION_ERROR")

    result = paginate(conn, f"{_SELECT} WHERE {' AND '.join(where)}", params, page=page, page_size=page_size, order_by=SORTS[sort])
    tags = load_tags(conn, [row["asset_id"] for row in result["items"]])
    result["items"] = [asset_payload(row, tags[row["asset_id"]]) for row in result["items"]]
    return result


def _open_task_sql() -> str:
    return "(t.status = 'DRAFT' OR (t.status = 'PUBLISHED' AND (t.deadline_at IS NULL OR t.deadline_at > ?)))"


def asset_detail(conn: DbConnection, asset_id: str) -> dict[str, Any]:
    row = load_asset(conn, asset_id, include_deleted=True)
    payload = _payload_for(conn, row["asset_id"])
    duplicates = conn.all(
        "SELECT asset_id, name, status FROM assets WHERE sha256 = ? AND asset_id <> ? AND deleted_at IS NULL ORDER BY created_at LIMIT 20",
        (row["sha256"], row["asset_id"]),
    )
    tasks = conn.all(
        f"""
        SELECT t.task_id, t.title, t.status, t.deadline_at, {_open_task_sql()} AS is_open
        FROM task_assets ta JOIN tasks t ON t.task_id = ta.task_id
        WHERE ta.asset_id = ? ORDER BY t.created_at DESC
        """,
        (now_str(), row["asset_id"]),
    )
    upload = conn.one("SELECT upload_id, precheck_json FROM upload_sessions WHERE asset_id = ?", (row["asset_id"],))
    payload["exactDuplicates"] = [{"assetId": d["asset_id"], "name": d["name"], "status": d["status"]} for d in duplicates]
    payload["tasks"] = [
        {"taskId": t["task_id"], "title": t["title"], "status": t["status"], "deadlineAt": _stamp(t["deadline_at"]), "open": bool(t["is_open"])}
        for t in tasks
    ]
    payload["precheck"] = json.loads(upload["precheck_json"]) if upload and upload.get("precheck_json") else None
    payload["uploadId"] = upload["upload_id"] if upload else None
    groups = conn.all(
        """
        SELECT g.id, g.kind, g.status FROM duplicate_members m JOIN duplicate_groups g ON g.id = m.group_id
        WHERE m.asset_id = ? ORDER BY g.id DESC
        """,
        (row["asset_id"],),
    )
    payload["duplicateGroups"] = [{"groupId": int(g["id"]), "kind": g["kind"], "status": g["status"]} for g in groups]
    return payload


# ---------------------------------------------------------------- M3 edit / state machine / delete


def update_asset(
    conn: DbConnection,
    user: dict,
    asset_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    category_code: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    row = load_asset(conn, asset_id)
    changes: dict[str, Any] = {}
    if name is not None and _clean_name(name) != row["name"]:
        changes["name"] = _clean_name(name)
    if description is not None and description.strip() != row["description"]:
        changes["description"] = description.strip()
    if category_code is not None and category_code != row["category_code"]:
        _check_category(conn, category_code)
        changes["category_code"] = category_code
    before_tags = load_tags(conn, [asset_id])[asset_id]
    new_tags = normalize_tags(tags) if tags is not None else before_tags
    tags_changed = sorted(new_tags) != sorted(before_tags)
    if not changes and not tags_changed:
        return _payload_for(conn, asset_id)

    if changes:
        sets = ", ".join(f"{column} = ?" for column in changes)
        conn.execute(f"UPDATE assets SET {sets}, updated_at = ? WHERE asset_id = ?", (*changes.values(), now_str(), asset_id))
    else:
        conn.execute("UPDATE assets SET updated_at = ? WHERE asset_id = ?", (now_str(), asset_id))
    before = {column: row[column] for column in changes}
    after = dict(changes)
    if tags_changed:
        replace_tags(conn, asset_id, new_tags)
        before["tags"], after["tags"] = before_tags, new_tags
    write_audit(
        conn, action="ASSET_UPDATE", operator=user, target_type="ASSET", target_id=asset_id,
        target_name=changes.get("name", row["name"]), detail={"before": before, "after": after},
    )
    # 名称、描述、标签变了：索引与合规检测由路由在事务提交后重新登记后台任务。
    return _payload_for(conn, asset_id)


def transition(conn: DbConnection, user: dict, row: dict, target: str, action: str) -> None:
    stamp = now_str()
    if target == "PUBLISHED":
        conn.execute(
            "UPDATE assets SET status = ?, published_at = COALESCE(published_at, ?), updated_at = ? WHERE asset_id = ?",
            (target, stamp, stamp, row["asset_id"]),
        )
    else:
        conn.execute("UPDATE assets SET status = ?, updated_at = ? WHERE asset_id = ?", (target, stamp, row["asset_id"]))
    write_audit(
        conn, action=action, operator=user, target_type="ASSET", target_id=row["asset_id"],
        target_name=row["name"], detail={"before": row["status"], "after": target},
    )


def publish(conn: DbConnection, user: dict, asset_id: str) -> dict[str, Any]:
    row = load_asset(conn, asset_id)
    if row["status"] == "PUBLISHED":
        return _payload_for(conn, asset_id)
    if row["risk_level"] == "HIGH":
        raise conflict("该素材合规风险为高，复核后才能上架", "RISK_REVIEW_REQUIRED")
    transition(conn, user, row, "PUBLISHED", "ASSET_PUBLISH")
    return _payload_for(conn, asset_id)


def offline(conn: DbConnection, user: dict, asset_id: str) -> dict[str, Any]:
    row = load_asset(conn, asset_id)
    if row["status"] == "OFFLINE":
        return _payload_for(conn, asset_id)
    if row["status"] != "PUBLISHED":
        raise conflict("只有已上架的素材才能下架", "INVALID_STATUS")
    transition(conn, user, row, "OFFLINE", "ASSET_OFFLINE")
    return _payload_for(conn, asset_id)


def delete(conn: DbConnection, user: dict, asset_id: str) -> dict[str, Any]:
    """Soft delete. The file stays in storage so the record can still be audited."""
    row = load_asset(conn, asset_id, include_deleted=True)
    if row["deleted_at"] is not None:
        return _payload_for(conn, asset_id)
    open_tasks = conn.all(
        f"SELECT t.task_id, t.title FROM task_assets ta JOIN tasks t ON t.task_id = ta.task_id WHERE ta.asset_id = ? AND {_open_task_sql()}",
        (asset_id, now_str()),
    )
    if open_tasks:
        names = "、".join(f"「{t['title']}」" for t in open_tasks[:3]) + (" 等" if len(open_tasks) > 3 else "")
        raise conflict(f"素材仍被未结束的任务 {names} 引用，不能删除", "ASSET_IN_USE")
    stamp = now_str()
    conn.execute("UPDATE assets SET deleted_at = ?, updated_at = ? WHERE asset_id = ?", (stamp, stamp, asset_id))
    write_audit(
        conn, action="ASSET_DELETE", operator=user, target_type="ASSET", target_id=asset_id,
        target_name=row["name"], detail={"status": row["status"]},
    )
    return _payload_for(conn, asset_id)


BATCH_ACTIONS = {
    "PUBLISH": (publish, "asset:publish", "ASSET_PUBLISH"),
    "OFFLINE": (offline, "asset:publish", "ASSET_OFFLINE"),
    "DELETE": (delete, "asset:delete", "ASSET_DELETE"),
}


def batch(conn: DbConnection, user: dict, action: str, asset_ids: list[str]) -> dict[str, Any]:
    """Each item succeeds or fails on its own; every check runs before any write of that item."""
    handler, _, audit_action = BATCH_ACTIONS[action]
    ids = list(dict.fromkeys(asset_ids))
    if not ids or len(ids) > MAX_BATCH:
        raise bad_request(f"一次最多处理 {MAX_BATCH} 个素材", "VALIDATION_ERROR")
    items = []
    for asset_id in ids:
        try:
            result = handler(conn, user, asset_id)
            items.append({"assetId": asset_id, "success": True, "status": result["status"], "deleted": result["deleted"]})
        except ApiError as error:
            items.append({"assetId": asset_id, "success": False, "errorCode": error.code, "message": error.message})
            write_audit(
                conn, action=audit_action, operator=user, target_type="ASSET", target_id=asset_id,
                detail={"batch": True}, result="FAILURE", error_code=error.code,
            )
    succeeded = sum(1 for item in items if item["success"])
    return {"action": action, "total": len(items), "succeeded": succeeded, "failed": len(items) - succeeded, "items": items}
