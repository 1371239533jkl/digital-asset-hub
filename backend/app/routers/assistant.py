"""M9 AI 助手接口：一句话找素材、文案生成、LLM 用量查询。

权限：
- 员工端（找素材、文案生成）：``assistant:use``
- 管理端（用量查询）：``stats:read``
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field

from .. import assistant
from ..auth import require
from ..db import DbConnection, get_db
from ..errors import bad_request
from ..llm import gateway

router = APIRouter(prefix="/api/assistant", tags=["AI 助手"])

can_use = require("assistant:use")
can_stats = require("stats:read")

AssetId = Path(pattern=r"^AS\d{11}$")

VALID_TONES = ("default", "formal", "casual", "promotion")


@router.get("/search", summary="一句话找素材（调用 M5 检索，模型解析条件）")
def find_assets(
    q: str = Query(..., min_length=1, max_length=200),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    user: dict = Depends(can_use),
    conn: DbConnection = Depends(get_db),
):
    return assistant.find_assets(conn, user, q, page=page, page_size=pageSize)


class CopyBody(BaseModel):
    tone: str = Field("default", description="default/formal/casual/promotion")
    length: int = Field(100, ge=20, le=300, description="文案字数（近似）")


@router.post("/copy/{assetId}", summary="文案生成（基于素材，结果过 M6 合规检测）")
def generate_copy(
    assetId: str = AssetId,
    body: CopyBody = ...,  # type: ignore[assignment]
    user: dict = Depends(can_use),
    conn: DbConnection = Depends(get_db),
):
    if body.tone not in VALID_TONES:
        raise bad_request(f"tone 只能是 {'/'.join(VALID_TONES)}", "VALIDATION_ERROR")
    return assistant.generate_copy(conn, user, assetId, tone=body.tone, length=body.length)


@router.get("/status", summary="当前 AI 助手是否可用（网关状态）")
def gateway_status(
    user: dict = Depends(can_use),
):
    return {
        "available": gateway.available(),
        "configured": bool(__import__("app.config", fromlist=["config"]).LLM_BASE_URL),
        "breakerOpen": not gateway.available() and bool(__import__("app.config", fromlist=["config"]).LLM_BASE_URL),
    }


@router.get("/admin/usage", summary="LLM 用量统计（管理端）")
def usage_summary(
    by: str = Query("day", description="day 或 user"),
    page: int = Query(1, ge=1),
    pageSize: int = Query(30, ge=1, le=100),
    user: dict = Depends(can_stats),
    conn: DbConnection = Depends(get_db),
):
    if by not in ("day", "user"):
        raise bad_request("by 只能是 day 或 user", "VALIDATION_ERROR")
    return assistant.usage_summary(conn, by=by, page=page, page_size=pageSize)
