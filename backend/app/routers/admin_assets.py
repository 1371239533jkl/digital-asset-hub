"""Admin asset management: list, create, publish/offline, preview, unpack, delete."""

import sqlite3

from fastapi import APIRouter, Depends, Query

from .. import config
from ..db import add_operation, get_db, new_request_id
from ..errors import bad_request, conflict, not_found, unavailable, unsupported_preview
from ..schemas import BatchIdsInput, CreateAssetInput
from ..security import require_admin
from ..serializers import (
    asset_payload,
    clamp_page_size,
    page_result,
    unique_keep_order,
)
from ..intelligence import index_asset
from ..services import (
    ensure_material_session,
    expand_archive,
    get_asset,
    insert_asset,
    mark_asset_deleted,
    preview_item_for,
    preview_payload,
    set_asset_status,
)
from ..timeutil import now_str

router = APIRouter(prefix="/api/admin/assets", tags=["素材管理"])


@router.get("", summary="管理员全部状态素材")
def list_assets(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    assetId: str | None = None,
    categoryCode: str | None = None,
    assetType: str | None = None,
    status: str | None = None,
    storageProvider: str | None = None,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    size = clamp_page_size(pageSize)
    sql = "SELECT * FROM assets WHERE deleted_at IS NULL AND parent_id IS NULL"
    params: list = []
    if categoryCode:
        sql += " AND category_code = ?"
        params.append(categoryCode)
    if assetType:
        sql += " AND asset_type = ?"
        params.append(assetType)
    if status:
        sql += " AND status = ?"
        params.append(status)
    if storageProvider:
        sql += " AND storage_provider = ?"
        params.append(storageProvider)
    if assetId:
        sql += " AND asset_id = ?"
        params.append(assetId)
    sql += " ORDER BY id DESC"
    rows = [dict(item) for item in conn.execute(sql, params).fetchall()]
    text = (keyword or "").strip().lower()
    if text:
        rows = [
            item
            for item in rows
            if text in item["name"].lower()
            or text in item["original_filename"].lower()
            or text in item["asset_id"].lower()
        ]
    items = [asset_payload(conn, item, admin=True) for item in rows]
    return page_result(items, page, size)


@router.post("", summary="创建普通素材草稿")
def create_asset(
    payload: CreateAssetInput,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    session = ensure_material_session(conn, payload.uploadSessionId, admin)
    if session["purpose"] != "MATERIAL":
        raise bad_request("该上传会话不能用于创建素材")
    if session["category_code"] == "CAMPAIGN":
        raise bad_request("活动素材必须通过任务发布流程创建")
    if session["status"] == "COMMITTED" and session.get("asset_id"):
        existing = get_asset(conn, session["asset_id"], include_deleted=True)
        if existing:
            return {"assetId": existing["asset_id"], "status": existing["status"]}
    if session["status"] != "FILE_READY":
        raise conflict("上传会话尚未就绪", "UPLOAD_NOT_READY")

    source = (config.DATA_DIR / session["file_path"]).resolve() if session.get("file_path") else None
    if source is None or not source.exists():
        raise unavailable("存储文件不存在，请重新上传")

    asset = insert_asset(
        conn,
        name=payload.name.strip(),
        asset_type=session["asset_type"],
        category_code=session["category_code"],
        mime_type=session["mime_type"],
        file_size=session["size"] or session["declared_size"],
        status="DRAFT",
        original_filename=session["filename"],
        file_path=session["file_path"],
        sha256=session.get("sha256"),
    )
    if asset["asset_type"] == "ARCHIVE":
        expand_archive(conn, asset, require_media=True)
    # Index extracted content, image fingerprints, and compliance hits after asset creation.
    index_asset(conn, asset, force=True)

    conn.execute(
        "UPDATE upload_sessions SET status = 'COMMITTED', asset_id = ?, updated_at = ? WHERE id = ?",
        (asset["asset_id"], now_str(), session["id"]),
    )
    add_operation(
        conn,
        action="UPLOAD",
        operator=admin,
        target_type="ASSET",
        target_id=asset["asset_id"],
        target_name=asset["name"],
        after_state="DRAFT",
        locator={"bucket": asset["bucket"], "objectKey": asset["object_key"]},
    )
    return {"assetId": asset["asset_id"], "status": "DRAFT"}


@router.post("/previews", summary="管理员批量获取素材预览地址")
def batch_previews(
    payload: BatchIdsInput,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    items = []
    for asset_id in unique_keep_order(payload.assetIds):
        items.append(preview_item_for(conn, asset_id, admin, admin=True))
    return {"items": items}


@router.post("/batch-delete", summary="批量删除素材和 OSS 文件")
def batch_delete(
    payload: BatchIdsInput,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    ids = unique_keep_order(payload.assetIds)
    items: list[dict] = []
    success = 0
    for index, asset_id in enumerate(ids):
        asset = get_asset(conn, asset_id, include_deleted=True)
        if asset is None:
            items.append({"assetId": asset_id, "error": {"code": "NOT_FOUND", "message": "素材不存在"}})
            continue
        if asset["task_id"]:
            items.append(
                {
                    "assetId": asset_id,
                    "error": {
                        "code": "ASSET_IN_USE",
                        "message": "素材已关联任务，请先保留任务素材并使用下架操作",
                    },
                }
            )
            continue
        if asset["status"] == "DELETED":
            items.append({"assetId": asset_id, "status": "DELETED"})
            success += 1
            continue
        mark_asset_deleted(conn, asset)
        add_operation(
            conn,
            action="DELETE",
            operator=admin,
            target_type="ASSET",
            target_id=asset_id,
            target_name=asset["name"],
            before_state=asset["status"],
            after_state="DELETED",
            request_id=new_request_id(f"batchdelete{index}"),
            locator={"bucket": asset["bucket"], "objectKey": asset["object_key"]},
        )
        items.append({"assetId": asset_id, "status": "DELETED"})
        success += 1
    return {
        "items": items,
        "total": len(ids),
        "successCount": success,
        "failedCount": len(ids) - success,
    }


@router.get("/{asset_id}", summary="管理员素材详情")
def asset_detail(
    asset_id: str,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise not_found("素材不存在")
    return asset_payload(conn, asset, admin=True)


@router.delete("/{asset_id}", summary="删除素材和 OSS 文件")
def delete_asset(
    asset_id: str,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    asset = get_asset(conn, asset_id, include_deleted=True)
    if asset is None:
        raise not_found("素材不存在")
    if asset["status"] == "DELETED":
        return {"assetId": asset_id, "status": "DELETED"}
    if asset["task_id"]:
        raise conflict(
            "素材已关联任务，请先保留任务素材并使用下架操作",
            "ASSET_IN_USE",
        )
    mark_asset_deleted(conn, asset)
    add_operation(
        conn,
        action="DELETE",
        operator=admin,
        target_type="ASSET",
        target_id=asset_id,
        target_name=asset["name"],
        before_state=asset["status"],
        after_state="DELETED",
        locator={"bucket": asset["bucket"], "objectKey": asset["object_key"]},
    )
    return {"assetId": asset_id, "status": "DELETED"}


@router.post("/{asset_id}/publish", summary="上架素材")
def publish_asset(
    asset_id: str,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise not_found("素材不存在")
    if asset["status"] == "PUBLISHED":
        return {"assetId": asset_id, "status": "PUBLISHED"}
    if asset["task_id"]:
        raise conflict("活动包必须通过任务发布流程上架", "ASSET_IN_USE")
    source = (config.DATA_DIR / asset["file_path"]).resolve() if asset.get("file_path") else None
    if source is None or not source.exists() or source.stat().st_size == 0:
        raise unavailable("存储文件不存在，无法上架")
    updated = set_asset_status(conn, asset, "PUBLISHED")
    add_operation(
        conn,
        action="PUBLISH",
        operator=admin,
        target_type="ASSET",
        target_id=asset_id,
        target_name=asset["name"],
        before_state=asset["status"],
        after_state="PUBLISHED",
        locator={"bucket": asset["bucket"], "objectKey": asset["object_key"]},
    )
    return {"assetId": asset_id, "status": updated["status"]}


@router.post("/{asset_id}/offline", summary="下架素材")
def offline_asset(
    asset_id: str,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise not_found("素材不存在")
    if asset["status"] == "OFFLINE":
        return {"assetId": asset_id, "status": "OFFLINE"}
    updated = set_asset_status(conn, asset, "OFFLINE")
    conn.execute("DELETE FROM tickets WHERE asset_id = ?", (asset_id,))
    add_operation(
        conn,
        action="OFFLINE",
        operator=admin,
        target_type="ASSET",
        target_id=asset_id,
        target_name=asset["name"],
        before_state=asset["status"],
        after_state="OFFLINE",
        locator={"bucket": asset["bucket"], "objectKey": asset["object_key"]},
    )
    return {"assetId": asset_id, "status": updated["status"]}


@router.post("/{asset_id}/preview", summary="管理员预览图片或视频")
def admin_preview(
    asset_id: str,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise not_found("素材不存在")
    if asset["asset_type"] == "ARCHIVE":
        raise unsupported_preview()
    return preview_payload(conn, asset, admin)


@router.post("/{asset_id}/unpack", summary="解包已有素材包或活动包")
def unpack_asset(
    asset_id: str,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise not_found("素材不存在")
    if asset["asset_type"] != "ARCHIVE" or asset.get("parent_id"):
        raise bad_request("仅素材包支持解包")
    existing = conn.execute(
        "SELECT 1 FROM assets WHERE parent_id = ? AND deleted_at IS NULL LIMIT 1",
        (asset_id,),
    ).fetchone()
    if not existing:
        expand_archive(conn, asset, require_media=True)
    fresh = get_asset(conn, asset_id)
    return asset_payload(conn, fresh, admin=True)
