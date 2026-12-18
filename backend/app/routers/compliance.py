"""M6 合规检测接口：检测结果查询、人工复核、违禁词与变体管理。

权限：``detection:review``（复核与词库管理），查询检测结果同权限。
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Path, Query
from pydantic import BaseModel, Field

from .. import compliance
from ..auth import require
from ..db import DbConnection, get_db, write_audit
from ..errors import bad_request, not_found
from ..timeutil import now_str

router = APIRouter(prefix="/api/admin/compliance", tags=["合规检测"])

can_review = require("detection:review")
can_manage_terms = require("term:manage")
AssetId = Path(pattern=r"^AS\d{11}$")


# ---------------------------------------------------------------- results


@router.get("/results", summary="合规检测结果列表")
def list_results(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    level: str | None = Query(None),
    reviewStatus: str | None = Query(None),
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    where = ["1=1"]
    params: list[object] = []
    if level:
        if level not in ("HIGH", "MEDIUM", "LOW"):
            raise bad_request(f"风险等级不合法：{level}", "VALIDATION_ERROR")
        where.append("r.level = ?")
        params.append(level)
    if reviewStatus:
        where.append("r.review_status = ?")
        params.append(reviewStatus)
    total = int(conn.scalar(
        f"SELECT COUNT(*) FROM compliance_results r WHERE {' AND '.join(where)}", params
    ) or 0)
    rows = conn.all(
        f"""
        SELECT r.*, a.name AS asset_name, a.asset_type, a.status AS asset_status
        FROM compliance_results r
        JOIN assets a ON a.asset_id = r.asset_id
        WHERE {' AND '.join(where)}
        ORDER BY r.score DESC, r.checked_at DESC
        LIMIT ? OFFSET ?
        """,
        (*params, pageSize, (page - 1) * pageSize),
    )
    return {
        "items": [
            {
                "assetId": r["asset_id"],
                "assetName": r["asset_name"],
                "assetType": r["asset_type"],
                "assetStatus": r["asset_status"],
                "score": r["score"],
                "level": r["level"],
                "hitCount": r["hit_count"],
                "reviewStatus": r["review_status"],
                "checkedAt": r["checked_at"],
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "pageSize": pageSize,
    }


@router.get("/{assetId}", summary="单个素材的合规检测结果（含命中明细）")
def get_result(
    assetId: str = AssetId,
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    payload = compliance.load_result(conn, assetId)
    if payload is None:
        raise not_found("该素材没有合规检测结果", "COMPLIANCE_RESULT_NOT_FOUND")
    return payload


@router.post("/{assetId}/rescan", summary="手动重扫一个素材")
def rescan_asset(
    assetId: str = AssetId,
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    asset = conn.one("SELECT * FROM assets WHERE asset_id = ? AND deleted_at IS NULL", (assetId,))
    if asset is None:
        raise not_found("素材不存在", "ASSET_NOT_FOUND")
    summary = compliance.scan_asset(conn, dict(asset))
    write_audit(
        conn, action="COMPLIANCE_RESCAN", operator=user["user_id"],
        target_type="ASSET", target_id=assetId,
        detail={"score": summary["score"], "level": summary["level"]},
        result="SUCCESS", error_code=None,
    )
    return summary


# ---------------------------------------------------------------- hits review


class ReviewBody(BaseModel):
    verdict: str = Field(..., description="CONFIRMED（确认违规）或 FALSE_POSITIVE（误判）")
    rejectVariant: bool = Field(False, description="误判时是否同时把该变体降级为 REJECTED")


@router.post("/hits/{hitId}/review", summary="复核单条命中（确认违规 / 误判）")
def review_hit(
    hitId: int = Path(..., ge=1),
    body: ReviewBody = Body(...),
    user: dict = Depends(can_review),
    conn: DbConnection = Depends(get_db),
):
    hit = conn.one("SELECT * FROM compliance_hits WHERE id = ?", (hitId,))
    if hit is None:
        raise not_found("命中记录不存在", "HIT_NOT_FOUND")
    if body.verdict not in ("CONFIRMED", "FALSE_POSITIVE"):
        raise bad_request("verdict 只能是 CONFIRMED 或 FALSE_POSITIVE", "VALIDATION_ERROR")
    verdict = "CONFIRMED" if body.verdict == "CONFIRMED" else "FALSE_POSITIVE"
    conn.execute(
        """
        UPDATE compliance_hits
        SET verdict = ?, reviewed_by = ?, reviewed_at = ?
        WHERE id = ?
        """,
        (verdict, user["user_id"], now_str(), hitId),
    )
    # 若误判且要求降级变体，则把 term_variants 中该词全部候选降级
    if body.rejectVariant and verdict == "FALSE_POSITIVE":
        conn.execute(
            """
            UPDATE term_variants
            SET status = 'REJECTED', reviewed_by = ?, reviewed_at = ?
            WHERE term_id = ? AND variant = ?
            """,
            (user["user_id"], now_str(), hit["term_id"], hit["matched_text"]),
        )
    # 若素材所有命中都已复核，更新 compliance_results.review_status
    unresolved = conn.scalar(
        """
        SELECT COUNT(*) FROM compliance_hits
        WHERE asset_id = ? AND verdict = 'PENDING'
        """,
        (hit["asset_id"],),
    )
    status = "PENDING" if unresolved else "REVIEWED"
    conn.execute(
        "UPDATE compliance_results SET review_status = ? WHERE asset_id = ?",
        (status, hit["asset_id"]),
    )
    write_audit(
        conn, action="COMPLIANCE_REVIEW", operator=user["user_id"],
        target_type="COMPLIANCE_HIT", target_id=str(hitId),
        detail={"verdict": verdict, "assetId": hit["asset_id"], "term": hit["term"]},
        result="SUCCESS", error_code=None,
    )
    return {"hitId": hitId, "verdict": verdict, "reviewStatus": status}


# ---------------------------------------------------------------- terms management


@router.get("/terms/list", summary="违禁词列表")
def list_terms(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    enabled: bool | None = Query(None),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    where = ["1=1"]
    params: list[object] = []
    if enabled is not None:
        where.append("enabled = ?")
        params.append(1 if enabled else 0)
    total = int(conn.scalar(
        f"SELECT COUNT(*) FROM forbidden_terms WHERE {' AND '.join(where)}", params
    ) or 0)
    rows = conn.all(
        f"""
        SELECT t.*, (SELECT COUNT(*) FROM term_variants v WHERE v.term_id = t.id AND v.status='APPROVED') AS approved_variants,
               (SELECT COUNT(*) FROM term_variants v WHERE v.term_id = t.id AND v.status='CANDIDATE') AS candidate_variants
        FROM forbidden_terms t
        WHERE {' AND '.join(where)}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, pageSize, (page - 1) * pageSize),
    )
    return {
        "items": [
            {
                "id": r["id"],
                "term": r["term"],
                "category": r["category"],
                "severity": r["severity"],
                "enabled": bool(r["enabled"]),
                "approvedVariants": r["approved_variants"],
                "candidateVariants": r["candidate_variants"],
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "pageSize": pageSize,
    }


class TermBody(BaseModel):
    term: str = Field(..., min_length=1, max_length=32)
    category: str = Field("GENERAL", max_length=32)
    severity: int = Field(3, ge=1, le=5)


@router.post("/terms", summary="新增违禁词")
def create_term(
    body: TermBody,
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    dup = conn.one("SELECT id FROM forbidden_terms WHERE term = ?", (body.term,))
    if dup is not None:
        raise bad_request("该违禁词已存在", "TERM_DUPLICATED")
    conn.execute(
        """
        INSERT INTO forbidden_terms (term, category, severity, enabled, created_by, created_at)
        VALUES (?, ?, ?, 1, ?, ?)
        """,
        (body.term, body.category, body.severity, user["user_id"], now_str()),
    )
    compliance.invalidate_cache()
    write_audit(
        conn, action="TERM_CREATE", operator=user["user_id"],
        target_type="FORBIDDEN_TERM", target_id=body.term,
        detail={"term": body.term, "severity": body.severity, "category": body.category},
        result="SUCCESS", error_code=None,
    )
    return {"term": body.term, "category": body.category, "severity": body.severity}


@router.patch("/terms/{termId}", summary="更新违禁词（类别、严重度、启用）")
def update_term(
    termId: int = Path(..., ge=1),
    body: dict = Body(...),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM forbidden_terms WHERE id = ?", (termId,))
    if row is None:
        raise not_found("违禁词不存在", "TERM_NOT_FOUND")
    category = body.get("category", row["category"])
    severity = int(body.get("severity", row["severity"]))
    enabled = 1 if body.get("enabled", bool(row["enabled"])) else 0
    if severity < 1 or severity > 5:
        raise bad_request("severity 必须在 1-5 之间", "VALIDATION_ERROR")
    conn.execute(
        "UPDATE forbidden_terms SET category = ?, severity = ?, enabled = ? WHERE id = ?",
        (category, severity, enabled, termId),
    )
    compliance.invalidate_cache()
    write_audit(
        conn, action="TERM_UPDATE", operator=user["user_id"],
        target_type="FORBIDDEN_TERM", target_id=row["term"],
        detail={"category": category, "severity": severity, "enabled": bool(enabled)},
        result="SUCCESS", error_code=None,
    )
    return {"id": termId, "category": category, "severity": severity, "enabled": bool(enabled)}


@router.delete("/terms/{termId}", summary="删除违禁词")
def delete_term(
    termId: int = Path(..., ge=1),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM forbidden_terms WHERE id = ?", (termId,))
    if row is None:
        raise not_found("违禁词不存在", " TERM_NOT_FOUND")
    conn.execute("DELETE FROM term_variants WHERE term_id = ?", (termId,))
    conn.execute("DELETE FROM forbidden_terms WHERE id = ?", (termId,))
    compliance.invalidate_cache()
    write_audit(
        conn, action="TERM_DELETE", operator=user["user_id"],
        target_type="FORBIDDEN_TERM", target_id=row["term"],
        detail={"term": row["term"]},
        result="SUCCESS", error_code=None,
    )
    return {"id": termId, "deleted": True}


# ---------------------------------------------------------------- variants


@router.get("/terms/{termId}/variants", summary="违禁词的变体列表")
def list_variants(
    termId: int = Path(..., ge=1),
    status: str | None = Query(None),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM forbidden_terms WHERE id = ?", (termId,))
    if row is None:
        raise not_found("违禁词不存在", "TERM_NOT_FOUND")
    where = ["term_id = ?"]
    params: list[object] = [termId]
    if status:
        if status not in ("CANDIDATE", "APPROVED", "REJECTED"):
            raise bad_request(f"变体状态不合法：{status}", "VALIDATION_ERROR")
        where.append("status = ?")
        params.append(status)
    rows = conn.all(
        f"""
        SELECT * FROM term_variants
        WHERE {' AND '.join(where)}
        ORDER BY created_at DESC, id DESC
        """,
        params,
    )
    return {
        "termId": termId,
        "term": row["term"],
        "items": [
            {
                "id": v["id"],
                "variant": v["variant"],
                "source": v["source"],
                "status": v["status"],
                "createdAt": v["created_at"],
                "reviewedAt": v["reviewed_at"],
            }
            for v in rows
        ],
    }


class VariantBody(BaseModel):
    variant: str = Field(..., min_length=1, max_length=64)
    source: str = Field("MANUAL", pattern="^(RULE|LLM|MANUAL)$")


@router.post("/terms/{termId}/variants", summary="新增变体（MANUAL 来源）")
def add_variant(
    termId: int = Path(..., ge=1),
    body: VariantBody = Body(...),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM forbidden_terms WHERE id = ?", (termId,))
    if row is None:
        raise not_found("违禁词不存在", "TERM_NOT_FOUND")
    dup = conn.one(
        "SELECT id FROM term_variants WHERE term_id = ? AND variant = ?",
        (termId, body.variant),
    )
    if dup is not None:
        raise bad_request("该变体已存在", "VARIANT_DUPLICATED")
    conn.execute(
        """
        INSERT INTO term_variants (term_id, variant, source, status, created_by, reviewed_by, created_at, reviewed_at)
        VALUES (?, ?, ?, 'APPROVED', ?, ?, ?, ?)
        """,
        (termId, body.variant, body.source, user["user_id"], user["user_id"], now_str(), now_str()),
    )
    compliance.invalidate_cache()
    write_audit(
        conn, action="VARIANT_CREATE", operator=user["user_id"],
        target_type="TERM_VARIANT", target_id=f"{termId}:{body.variant}",
        detail={"term": row["term"], "variant": body.variant, "source": body.source},
        result="SUCCESS", error_code=None,
    )
    return {"termId": termId, "variant": body.variant, "status": "APPROVED"}


@router.post("/terms/{termId}/generate", summary="生成规则变体候选（需人工审核）")
def generate_variants(
    termId: int = Path(..., ge=1),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    row = conn.one("SELECT * FROM forbidden_terms WHERE id = ?", (termId,))
    if row is None:
        raise not_found("违禁词不存在", "TERM_NOT_FOUND")
    generated = compliance.generate_rule_variants(row["term"])
    inserted = 0
    for v in generated:
        dup = conn.one(
            "SELECT id FROM term_variants WHERE term_id = ? AND variant = ?",
            (termId, v),
        )
        if dup is not None:
            continue
        conn.execute(
            """
            INSERT INTO term_variants (term_id, variant, source, status, created_by, created_at)
            VALUES (?, ?, 'RULE', 'CANDIDATE', ?, ?)
            """,
            (termId, v, user["user_id"], now_str()),
        )
        inserted += 1
    write_audit(
        conn, action="VARIANT_GENERATE", operator=user["user_id"],
        target_type="FORBIDDEN_TERM", target_id=row["term"],
        detail={"generated": inserted},
        result="SUCCESS", error_code=None,
    )
    return {"termId": termId, "generated": inserted}


class VariantReviewBody(BaseModel):
    status: str = Field(..., pattern="^(APPROVED|REJECTED)$")


@router.patch("/terms/{termId}/variants/{variantId}", summary="审核一个变体（通过 / 拒绝）")
def review_variant(
    termId: int = Path(..., ge=1),
    variantId: int = Path(..., ge=1),
    body: VariantReviewBody = Body(...),
    user: dict = Depends(can_manage_terms),
    conn: DbConnection = Depends(get_db),
):
    v = conn.one(
        "SELECT * FROM term_variants WHERE id = ? AND term_id = ?",
        (variantId, termId),
    )
    if v is None:
        raise not_found("变体不存在", "VARIANT_NOT_FOUND")
    conn.execute(
        "UPDATE term_variants SET status = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
        (body.status, user["user_id"], now_str(), variantId),
    )
    compliance.invalidate_cache()
    write_audit(
        conn, action="VARIANT_REVIEW", operator=user["user_id"],
        target_type="TERM_VARIANT", target_id=str(variantId),
        detail={"termId": termId, "variant": v["variant"], "status": body.status},
        result="SUCCESS", error_code=None,
    )
    return {"id": variantId, "status": body.status}
