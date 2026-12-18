"""M2 分片上传接口（需要 ``asset:write``）。

流程：``POST /api/admin/uploads`` 建会话 → ``PUT .../chunks/{index}`` 逐片上传
（请求体为原始字节，可带 ``X-Chunk-MD5``）→ ``GET`` 查询缺失分片续传 →
``POST .../complete`` 合并、校验并预检 → 素材入库接口引用 ``uploadId``。
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .. import assets, config, jobs, uploads
from ..auth import require
from ..db import DbConnection, get_db
from ..errors import bad_request, too_large

router = APIRouter(prefix="/api/admin/uploads", tags=["素材上传"])

can_upload = require("asset:write")
UploadId = Path(pattern=r"^[0-9a-f]{32}$")


class UploadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    fileSize: int = Field(ge=1)
    sha256: str | None = Field(None, pattern=r"^[0-9a-fA-F]{64}$", description="可选；提供后合并时比对")
    chunkSize: int | None = Field(None, ge=1, description="可选；会被限制在服务端允许范围内")


class UploadCommit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    categoryCode: str = Field(min_length=1, max_length=64)
    description: str = Field("", max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    confirmed: bool = Field(False, description="预检发现重复或高风险时必须为 true")


@router.post("", status_code=201, summary="创建上传会话")
def create_upload(payload: UploadCreate, user: dict = Depends(can_upload), conn: DbConnection = Depends(get_db)):
    return uploads.create_session(
        conn, user, filename=payload.filename, file_size=payload.fileSize, sha256=payload.sha256, chunk_size=payload.chunkSize
    )


@router.get("/{upload_id}", summary="查询上传进度（含缺失分片，用于断点续传）")
def get_upload(upload_id: str = UploadId, user: dict = Depends(can_upload), conn: DbConnection = Depends(get_db)):
    return uploads.session_payload(conn, uploads.load_session(conn, user, upload_id))


@router.put("/{upload_id}/chunks/{index}", summary="上传一个分片（原始字节）")
async def put_chunk(
    request: Request,
    index: int,
    upload_id: str = UploadId,
    x_chunk_md5: str | None = Header(None, pattern=r"^[0-9a-fA-F]{32}$"),
    user: dict = Depends(can_upload),
    conn: DbConnection = Depends(get_db),
):
    limit = config.MAX_CHUNK_SIZE
    body = bytearray()
    async for part in request.stream():
        body.extend(part)
        if len(body) > limit:
            raise too_large("分片超过允许大小")
    if not body:
        raise bad_request("分片内容为空", "EMPTY_CHUNK")
    return await run_in_threadpool(uploads.store_chunk, conn, user, upload_id, index, bytes(body), x_chunk_md5)


@router.post("/{upload_id}/complete", summary="合并分片、校验并预检（幂等）")
def complete_upload(upload_id: str = UploadId, user: dict = Depends(can_upload), conn: DbConnection = Depends(get_db)):
    return uploads.complete(conn, user, upload_id)


@router.post("/{upload_id}/commit", status_code=201, summary="确认入库，生成草稿素材（幂等）；指纹、索引和合规检测在后台完成")
def commit_upload(
    payload: UploadCommit,
    background: BackgroundTasks,
    upload_id: str = UploadId,
    user: dict = Depends(can_upload),
    conn: DbConnection = Depends(get_db),
):
    result = assets.commit_upload(
        conn,
        user,
        upload_id,
        name=payload.name,
        category_code=payload.categoryCode,
        description=payload.description,
        tags=payload.tags,
        confirmed=payload.confirmed,
    )
    if result["indexStatus"] == "PENDING":
        # 后台任务用自己的连接：必须先把入库事务提交，任务才读得到这条素材
        conn.commit()
        background.add_task(jobs.run_asset_jobs, result["assetId"])
    return result


@router.delete("/{upload_id}", status_code=204, summary="取消上传并清理暂存文件")
def cancel_upload(upload_id: str = UploadId, user: dict = Depends(can_upload), conn: DbConnection = Depends(get_db)) -> None:
    uploads.cancel(conn, user, upload_id)
