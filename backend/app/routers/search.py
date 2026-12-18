"""M5 检索接口：关键词检索、内容相似检索、以图搜图。

检索对员工与素材管理员开放（``asset:read`` 或 ``asset:write``）；员工只检索已上架素材，
管理员还能检索草稿。以图搜图支持上传图片字节（原始请求体）或指定库内素材。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Request

from .. import search
from ..auth import require_any
from ..db import DbConnection, get_db
from ..errors import bad_request

router = APIRouter(prefix="/api/search", tags=["检索"])

can_search = require_any("asset:read", "asset:write")
AssetId = Path(pattern=r"^AS\d{11}$")


@router.get("", summary="关键词检索（倒排索引 + BM25 打分，返回命中片段）")
def keyword_search(
    q: str = Query(..., min_length=1, max_length=100, description="关键词；中文按二元组，英文按单词"),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    categoryCode: str | None = Query(None, max_length=64),
    assetType: str | None = Query(None),
    tag: str | None = Query(None, max_length=20),
    user: dict = Depends(can_search),
    conn: DbConnection = Depends(get_db),
):
    return search.keyword_search(
        conn, user, query=q, page=page, page_size=pageSize, category_code=categoryCode, asset_type=assetType, tag=tag
    )


@router.get("/similar", summary="相似素材检索（正文向量余弦 / 图片指纹距离）")
def similar_assets(
    assetId: str = AssetId,
    mode: Literal["content", "image"] = Query("content"),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    pRadius: int | None = Query(None, ge=1, le=search.MAX_RADIUS, description="图片模式的 pHash 距离上限"),
    dRadius: int | None = Query(None, ge=1, le=search.MAX_RADIUS, description="图片模式的 dHash 距离上限"),
    user: dict = Depends(can_search),
    conn: DbConnection = Depends(get_db),
):
    if mode == "image":
        return search.image_search(
            conn, user, asset_id=assetId, p_radius=pRadius, d_radius=dRadius, page=page, page_size=pageSize
        )
    return search.similar_content(conn, user, assetId, page=page, page_size=pageSize)


@router.post("/image", summary="以图搜图：请求体为图片原始字节，返回相似素材")
async def search_by_image(
    request: Request,
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    pRadius: int | None = Query(None, ge=1, le=search.MAX_RADIUS),
    dRadius: int | None = Query(None, ge=1, le=search.MAX_RADIUS),
    user: dict = Depends(can_search),
    conn: DbConnection = Depends(get_db),
):
    limit = search.MAX_IMAGE_QUERY_BYTES
    body = bytearray()
    async for part in request.stream():
        body.extend(part)
        if len(body) > limit:
            raise bad_request("检索图片过大", "FILE_TOO_LARGE")
    if not body:
        raise bad_request("请求体为空", "VALIDATION_ERROR")
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(
        search.image_search,
        conn,
        user,
        image_bytes=bytes(body),
        p_radius=pRadius,
        d_radius=dRadius,
        page=page,
        page_size=pageSize,
    )
