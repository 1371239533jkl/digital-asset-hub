"""员工端接口：素材广场、预览、下载票据与文件代理、我的下载。

- 浏览 / 详情 / 预览票据：``asset:read``（员工）或 ``asset:write``（素材管理员，可看草稿）。
- 下载票据：``asset:download``；``GET /api/files/{ticket}`` 本身不要求登录态，凭一次性票据下载。
- ``GET|HEAD /api/previews/{ticket}``：可直接放进 ``<img>`` / ``<video>``，支持 ``?w=`` 缩略图与 Range。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Path, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import library
from ..auth import current_user, require, require_any
from ..db import DbConnection, get_db

router = APIRouter(prefix="/api")

can_browse = require_any("asset:read", "asset:write")
can_download = require("asset:download")
AssetId = Path(pattern=r"^AS\d{11}$")
Ticket = Path(pattern=r"^[A-Za-z0-9_-]{16,128}$")
BROWSE, FILES, MINE = ["素材广场"], ["文件票据"], ["我的下载"]


class PreviewBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assetIds: list[str] = Field(min_length=1, max_length=library.MAX_PREVIEW_BATCH)


class DownloadTicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    taskId: str | None = Field(None, min_length=1, max_length=20, description="在任务里下载时带上，计入任务统计")


def _respond(reply: library.FileReply, *, head: bool = False) -> Response:
    if head or isinstance(reply.body, bytes):
        return Response(
            content=b"" if head else reply.body,
            status_code=reply.status,
            media_type=reply.media_type,
            headers=reply.headers,
        )
    return StreamingResponse(reply.body, status_code=reply.status, media_type=reply.media_type, headers=reply.headers)


@router.get("/assets", tags=BROWSE, summary="已上架素材列表（数据库分页）")
def browse_assets(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    keyword: str | None = Query(None, max_length=100, description="素材编号精确匹配，或名称/描述/文件名/标签模糊匹配"),
    categoryCode: str | None = Query(None, max_length=64),
    assetType: str | None = Query(None),
    tag: str | None = Query(None, max_length=20),
    sort: str = Query("createdAt", description="createdAt / createdAtAsc / updatedAt / name / fileSize"),
    _: dict = Depends(can_browse),
    conn: DbConnection = Depends(get_db),
):
    return library.browse(
        conn,
        page=page,
        page_size=pageSize,
        keyword=keyword,
        category_code=categoryCode,
        asset_type=assetType,
        tag=tag,
        sort=sort,
    )


@router.post("/assets/previews", tags=BROWSE, summary="批量获取预览 / 缩略图地址（每项单独返回）")
def batch_previews(payload: PreviewBatch, user: dict = Depends(can_browse), conn: DbConnection = Depends(get_db)):
    return library.preview_tickets(conn, user, payload.assetIds)


@router.get("/assets/{asset_id}", tags=BROWSE, summary="素材详情")
def asset_detail(asset_id: str = AssetId, user: dict = Depends(can_browse), conn: DbConnection = Depends(get_db)):
    return library.detail(conn, user, asset_id)


@router.post("/assets/{asset_id}/preview", tags=BROWSE, summary="获取预览 / 缩略图地址")
def preview_ticket(asset_id: str = AssetId, user: dict = Depends(can_browse), conn: DbConnection = Depends(get_db)):
    return library.preview_ticket(conn, user, asset_id)


@router.post("/assets/{asset_id}/download-ticket", tags=FILES, summary="申请一次性下载票据")
@router.post("/assets/{asset_id}/download", tags=FILES, summary="申请下载票据（兼容路径）", include_in_schema=False)
def download_ticket(
    payload: DownloadTicketInput | None = None,
    asset_id: str = AssetId,
    user: dict = Depends(can_download),
    conn: DbConnection = Depends(get_db),
):
    return library.download_ticket(conn, user, asset_id, payload.taskId if payload else None)


@router.get("/previews/{ticket}", tags=FILES, summary="预览内容（支持 ?w= 缩略图与 Range）")
def preview_content(
    ticket: str = Ticket,
    w: int | None = Query(None, description="缩略图宽度：120 / 240 / 480 / 720"),
    range_header: str | None = Header(None, alias="Range"),
    if_range: str | None = Header(None, alias="If-Range"),
    conn: DbConnection = Depends(get_db),
):
    return _respond(library.serve_preview(conn, ticket, width=w, range_header=range_header, if_range=if_range))


@router.head("/previews/{ticket}", tags=FILES, summary="预览内容响应头")
def preview_head(
    ticket: str = Ticket,
    w: int | None = Query(None),
    range_header: str | None = Header(None, alias="Range"),
    if_range: str | None = Header(None, alias="If-Range"),
    conn: DbConnection = Depends(get_db),
):
    reply = library.serve_preview(conn, ticket, width=w, range_header=range_header, if_range=if_range)
    return _respond(reply, head=True)


@router.get("/files/{ticket}", tags=FILES, summary="凭一次性票据下载原文件（写下载记录）")
def download_file(ticket: str = Ticket, conn: DbConnection = Depends(get_db)):
    return _respond(library.serve_download(conn, ticket))


@router.get("/my/downloads", tags=MINE, summary="本人下载记录")
@router.get("/downloads", tags=MINE, summary="本人下载记录（别名）", include_in_schema=False)
def my_downloads(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    user: dict = Depends(current_user),
    conn: DbConnection = Depends(get_db),
):
    return library.my_downloads(conn, user, page=page, page_size=pageSize)
