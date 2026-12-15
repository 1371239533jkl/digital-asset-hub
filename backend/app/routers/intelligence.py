"""Duplicate review, content compliance and employee assistant endpoints."""

import json
import re
import sqlite3
from collections import defaultdict

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from ..db import add_operation, get_db
from ..errors import forbidden, not_found
from ..intelligence import hamming_distance, index_asset, intelligence_payload
from ..security import get_current_user, require_admin, require_business_user
from ..serializers import asset_payload, clamp_page_size, page_result
from ..timeutil import now_str

router = APIRouter(tags=["智能检索与内容治理"])


class AssistantInput(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    assetId: str | None = Field(default=None, max_length=64)


def _live_assets(conn, *, published_only: bool = False):
    sql = "SELECT * FROM assets WHERE deleted_at IS NULL AND parent_id IS NULL"
    if published_only:
        sql += " AND status = 'PUBLISHED'"
    return [dict(row) for row in conn.execute(sql + " ORDER BY id DESC").fetchall()]


def _usage(conn, user, action: str, query: str, result_count: int) -> None:
    conn.execute(
        "INSERT INTO assistant_usage (user_id, action, input_length, result_count, created_at) VALUES (?, ?, ?, ?, ?)",
        (user["user_id"], action, len(query), result_count, now_str()),
    )


@router.get("/api/admin/intelligence/duplicates", summary="查看素材重复与相似组")
def duplicate_groups(
    threshold: int = Query(8, ge=0, le=16),
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    groups = []
    seen = set()
    assets = _live_assets(conn)
    indexed = [(asset, index_asset(conn, asset)) for asset in assets if asset["asset_type"] == "IMAGE"]
    for i, (asset, feature) in enumerate(indexed):
        phash = feature.get("perceptual_hash")
        if not phash or asset["asset_id"] in seen:
            continue
        matches = []
        for other, other_feature in indexed[i + 1:]:
            other_hash = other_feature.get("perceptual_hash")
            if other_hash:
                distance = hamming_distance(phash, other_hash)
                if distance <= threshold:
                    matches.append({"asset": asset_payload(conn, other, admin=True), "distance": distance})
        if matches:
            seen.add(asset["asset_id"])
            seen.update(item["asset"]["assetId"] for item in matches)
            groups.append({"asset": asset_payload(conn, asset, admin=True), "matches": matches, "reviewStatus": "PENDING"})
    return {"items": groups, "threshold": threshold, "algorithm": "aHash-64", "total": len(groups)}


@router.get("/api/admin/intelligence/assets/{asset_id}", summary="素材内容索引与合规检测详情")
def asset_intelligence(asset_id: str, _: dict = Depends(require_admin), conn: sqlite3.Connection = Depends(get_db)):
    asset = conn.execute("SELECT * FROM assets WHERE asset_id = ? AND deleted_at IS NULL", (asset_id,)).fetchone()
    if not asset:
        raise not_found("素材不存在")
    indexed = index_asset(conn, dict(asset), force=True)
    return intelligence_payload(indexed)


@router.post("/api/assistant/search", summary="员工自然语言素材检索")
def assistant_search(payload: AssistantInput, user: dict = Depends(require_business_user), conn: sqlite3.Connection = Depends(get_db)):
    if user["role"] == "REVIEW":
        return {"items": [], "total": 0, "mode": "RULES", "message": "审核账号仅可查看空列表"}
    terms = [term for term in re.findall(r"[\w\u3400-\u9fff]+", payload.query.lower()) if len(term) > 1]
    results = []
    for asset in _live_assets(conn, published_only=True):
        feature = index_asset(conn, asset)
        haystack = " ".join((asset["name"], asset["original_filename"], feature.get("extracted_text", ""))).lower()
        matched = [term for term in terms if term in haystack]
        if matched:
            results.append((len(matched), asset))
    results.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    items = [asset_payload(conn, asset, admin=False) for _, asset in results[:20]]
    _usage(conn, user, "SEARCH", payload.query, len(items))
    return {"items": items, "total": len(items), "mode": "RULES", "keywords": terms, "message": "按素材名称、文件名和已提取正文匹配"}


@router.post("/api/assistant/copy", summary="生成素材宣传文案")
def assistant_copy(payload: AssistantInput, user: dict = Depends(require_business_user), conn: sqlite3.Connection = Depends(get_db)):
    if user["role"] == "REVIEW":
        raise forbidden("审核账号不能使用文案助手")
    asset = conn.execute("SELECT * FROM assets WHERE asset_id = ? AND status = 'PUBLISHED' AND deleted_at IS NULL", (payload.assetId or "",)).fetchone()
    if not asset:
        raise not_found("请选择一项已上架素材")
    safe_name = re.sub(r"[\r\n\t]+", " ", asset["name"]).strip()[:80]
    intent = re.sub(r"[\r\n\t]+", " ", payload.query).strip()[:120]
    copy = f"{safe_name}上新啦！{intent or '精选好物，欢迎到店体验。'}欢迎到店了解详情。具体活动内容及价格以门店实际信息为准。"
    copy = re.sub(r"(?:加微信|扫码返现|保证治愈|绝对第一)", "", copy)
    _usage(conn, user, "COPY", payload.query, 1)
    return {"text": copy, "mode": "TEMPLATE", "notice": "模板生成结果，请核对商品信息、价格和活动规则后再发布。"}


@router.get("/api/admin/intelligence/metrics", summary="内容治理与助手使用统计")
def intelligence_metrics(_: dict = Depends(require_admin), conn: sqlite3.Connection = Depends(get_db)):
    total = conn.execute("SELECT COUNT(*) AS value FROM asset_intelligence").fetchone()["value"]
    flagged = conn.execute("SELECT COUNT(*) AS value FROM asset_intelligence WHERE compliance_score > 0").fetchone()["value"]
    usage = conn.execute("SELECT action, COUNT(*) AS value FROM assistant_usage GROUP BY action").fetchall()
    return {"indexedAssets": total, "flaggedAssets": flagged, "assistantUsage": {row["action"].lower(): row["value"] for row in usage}}
