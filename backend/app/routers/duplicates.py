"""M4 重复 / 相似素材组接口（素材管理员）。

查看与“不是重复”“忽略”需要 ``detection:review``；合并会下架其余素材并转移标签与任务引用，
所以还需要 ``asset:publish``。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from .. import duplicates
from ..auth import require
from ..db import DbConnection, get_db

router = APIRouter(prefix="/api/admin/duplicates", tags=["重复检测"])

can_review = require("detection:review")
can_merge = require("detection:review", "asset:publish")
GroupId = Path(ge=1)


class MergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keepAssetId: str | None = Field(None, pattern=r"^AS\d{11}$", description="不填则采用系统推荐的保留项")
    note: str = Field("", max_length=200)


class ReviewNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field("", max_length=200)


@router.get("", summary="重复 / 相似组列表（数据库分页，默认只看待处理）")
def list_groups(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    status: Literal["PENDING", "MERGED", "DISMISSED", "IGNORED", "ALL"] = Query("PENDING"),
    kind: Literal["EXACT", "SIMILAR"] | None = Query(None),
    _: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    return duplicates.list_groups(conn, page=page, page_size=pageSize, status=None if status == "ALL" else status, kind=kind)


@router.post("/scan", summary="补算缺失的图片指纹并重新建组（阈值调整后可重建）")
def scan(
    limit: int = Query(500, ge=1, le=5000, description="本次最多补算多少张图片的指纹"),
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    return duplicates.scan(conn, user, limit=limit)


@router.get("/{group_id}", summary="重复组详情")
def get_group(group_id: int = GroupId, _: dict = Depends(can_review), conn: DbConnection = Depends(get_db)):
    return duplicates.get_group(conn, group_id)


@router.post("/{group_id}/merge", summary="确认重复并合并：保留项继承标签与任务引用，其余下架")
def merge_group(
    payload: MergeRequest,
    group_id: int = GroupId,
    user: dict = Depends(can_merge),
    conn: DbConnection = Depends(get_db),
):
    return duplicates.merge(conn, user, group_id, payload.keepAssetId, payload.note)


@router.post("/{group_id}/dismiss", summary="不是重复：成对关系记入白名单，之后不再提示")
def dismiss_group(
    payload: ReviewNote,
    group_id: int = GroupId,
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    return duplicates.dismiss(conn, user, group_id, payload.note)


@router.post("/{group_id}/ignore", summary="忽略：暂不处理，不进白名单")
def ignore_group(
    payload: ReviewNote,
    group_id: int = GroupId,
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    return duplicates.ignore(conn, user, group_id, payload.note)
