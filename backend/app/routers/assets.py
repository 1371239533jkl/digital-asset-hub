"""M3 素材管理接口（管理端）。

列表与详情、编辑需要 ``asset:write``；上下架需要 ``asset:publish``；删除需要 ``asset:delete``。
批量接口按动作逐项校验对应权限，每条素材单独返回结果。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from .. import assets, jobs
from ..auth import has_permission, require, require_any
from ..db import DbConnection, get_db
from ..errors import forbidden

router = APIRouter(prefix="/api/admin/assets", tags=["素材管理"])

can_manage = require("asset:write")
can_publish = require("asset:publish")
can_delete = require("asset:delete")
can_batch = require_any("asset:publish", "asset:delete")
AssetId = Path(pattern=r"^AS\d{11}$")


class AssetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = Field(None, max_length=2000)
    categoryCode: str | None = Field(None, min_length=1, max_length=64)
    tags: list[str] | None = Field(None, max_length=assets.MAX_TAGS)


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["PUBLISH", "OFFLINE", "DELETE"]
    assetIds: list[str] = Field(min_length=1, max_length=assets.MAX_BATCH)


@router.get("", summary="素材列表（多条件筛选，数据库分页）")
def list_assets(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    keyword: str | None = Query(None, max_length=100, description="素材编号精确匹配，或名称/描述/文件名/标签模糊匹配"),
    categoryCode: str | None = Query(None, max_length=64),
    assetType: str | None = Query(None),
    status: str | None = Query(None),
    riskLevel: str | None = Query(None),
    tag: str | None = Query(None, max_length=20),
    createdBy: str | None = Query(None, max_length=32),
    dateFrom: str | None = Query(None, description="YYYY-MM-DD"),
    dateTo: str | None = Query(None, description="YYYY-MM-DD"),
    deleted: bool = Query(False, description="true 时只看已删除素材"),
    sort: str = Query("createdAt", description="createdAt / createdAtAsc / updatedAt / name / fileSize"),
    _: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    return assets.list_assets(
        conn,
        page=page,
        page_size=pageSize,
        keyword=keyword,
        category_code=categoryCode,
        asset_type=assetType,
        status=status,
        tag=tag,
        created_by=createdBy,
        date_from=dateFrom,
        date_to=dateTo,
        risk_level=riskLevel,
        deleted=deleted,
        sort=sort,
    )


@router.post("/batch", summary="批量上架 / 下架 / 删除（每项单独返回结果）")
def batch_assets(payload: BatchRequest, user: dict = Depends(can_batch), conn: DbConnection = Depends(get_db)):
    perm = assets.BATCH_ACTIONS[payload.action][1]
    if not has_permission(user, perm):
        raise forbidden(f"缺少权限：{perm}", "PERMISSION_DENIED")
    return assets.batch(conn, user, payload.action, payload.assetIds)


@router.get("/{asset_id}", summary="素材详情")
def get_asset(asset_id: str = AssetId, _: dict = Depends(can_manage), conn: DbConnection = Depends(get_db)):
    return assets.asset_detail(conn, asset_id)


@router.patch("/{asset_id}", summary="编辑素材信息")
def update_asset(
    payload: AssetUpdate,
    asset_id: str = AssetId,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
    background: BackgroundTasks = None,  # type: ignore[assignment]
):
    result = assets.update_asset(
        conn,
        user,
        asset_id,
        name=payload.name,
        description=payload.description,
        category_code=payload.categoryCode,
        tags=payload.tags,
    )
    background.add_task(jobs.run_asset_jobs, asset_id)  # 编辑后重建索引并重新检测
    return result


@router.post("/{asset_id}/publish", summary="上架")
def publish_asset(asset_id: str = AssetId, user: dict = Depends(can_publish), conn: DbConnection = Depends(get_db)):
    return assets.publish(conn, user, asset_id)


@router.post("/{asset_id}/offline", summary="下架")
def offline_asset(asset_id: str = AssetId, user: dict = Depends(can_publish), conn: DbConnection = Depends(get_db)):
    return assets.offline(conn, user, asset_id)


@router.delete("/{asset_id}", summary="软删除（被未结束任务引用时拒绝）")
def delete_asset(asset_id: str = AssetId, user: dict = Depends(can_delete), conn: DbConnection = Depends(get_db)):
    return assets.delete(conn, user, asset_id)
