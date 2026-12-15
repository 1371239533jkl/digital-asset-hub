"""Employee-facing published assets: list, detail, preview, download."""

import sqlite3

from fastapi import APIRouter, Depends, Query

from ..db import get_db
from ..errors import forbidden, not_found, unsupported_preview
from ..schemas import BatchIdsInput, DownloadInput
from ..security import ensure_business_allowed, get_current_user
from ..serializers import asset_payload, batch_preview_item, clamp_page_size, page_result, unique_keep_order
from ..services import (
    download_result,
    ensure_download_allowed,
    get_asset,
    preview_payload,
    public_visible,
)

router = APIRouter(prefix="/api/assets", tags=["素材（已上架）"])


def _keyword_match(asset: dict, keyword: str) -> bool:
    value = keyword.lower()
    return (
        value in asset["name"].lower()
        or value in asset["original_filename"].lower()
        or value in asset["asset_id"].lower()
    )


@router.get("", summary="已上架素材列表")
def list_assets(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    assetId: str | None = None,
    categoryCode: str | None = None,
    assetType: str | None = None,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    ensure_business_allowed(user)
    size = clamp_page_size(pageSize)
    if user["role"] == "REVIEW":
        return page_result([], page, size)

    sql = "SELECT * FROM assets WHERE deleted_at IS NULL AND parent_id IS NULL AND status = 'PUBLISHED'"
    params: list = []
    if categoryCode:
        sql += " AND category_code = ?"
        params.append(categoryCode)
    if assetType:
        sql += " AND asset_type = ?"
        params.append(assetType)
    if assetId:
        sql += " AND asset_id = ?"
        params.append(assetId)
    sql += " ORDER BY id DESC"
    rows = [dict(item) for item in conn.execute(sql, params).fetchall()]
    text = (keyword or "").strip()
    if text:
        rows = [item for item in rows if _keyword_match(item, text)]
    items = [asset_payload(conn, item, admin=False) for item in rows]
    return page_result(items, page, size)


@router.get("/{asset_id}", summary="已上架素材详情")
def asset_detail(
    asset_id: str,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    ensure_business_allowed(user)
    if user["role"] == "REVIEW":
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    asset = get_asset(conn, asset_id)
    if asset is None or not public_visible(conn, asset):
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    return asset_payload(conn, asset, admin=False)


@router.post("/previews", summary="批量获取已上架素材预览地址")
def batch_previews(
    payload: BatchIdsInput,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    ensure_business_allowed(user)
    if user["role"] == "REVIEW":
        raise forbidden()
    items = []
    for asset_id in unique_keep_order(payload.assetIds):
        asset = get_asset(conn, asset_id)
        if asset is None:
            items.append(batch_preview_item(asset_id, error_code="NOT_FOUND", error_message="素材不存在"))
            continue
        if not public_visible(conn, asset):
            items.append(
                batch_preview_item(
                    asset_id,
                    error_code="ASSET_NOT_AVAILABLE",
                    error_message="素材不存在或已下架",
                )
            )
            continue
        if asset["asset_type"] == "ARCHIVE":
            items.append(
                batch_preview_item(
                    asset_id,
                    error_code="PREVIEW_UNSUPPORTED",
                    error_message="该文件类型不支持在线预览",
                )
            )
            continue
        payload_item = preview_payload(conn, asset, user)
        payload_item["assetId"] = asset_id
        items.append(payload_item)
    return {"items": items}


@router.post("/{asset_id}/preview", summary="获取已上架图片或视频预览地址")
def preview_asset(
    asset_id: str,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    ensure_business_allowed(user)
    if user["role"] == "REVIEW":
        raise forbidden()
    asset = get_asset(conn, asset_id)
    if asset is None or not public_visible(conn, asset):
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    if asset["asset_type"] == "ARCHIVE":
        raise unsupported_preview()
    return preview_payload(conn, asset, user)


@router.post("/{asset_id}/download", summary="申请下载票据")
def download_asset(
    asset_id: str,
    payload: DownloadInput,
    user: dict = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    ensure_business_allowed(user)
    if user["role"] == "REVIEW":
        raise forbidden()
    asset = get_asset(conn, asset_id)
    if asset is None or not public_visible(conn, asset):
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    ensure_download_allowed(conn, asset, user)
    return download_result(conn, asset, user, payload.requestId)
