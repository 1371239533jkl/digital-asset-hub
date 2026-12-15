"""M3 素材分类：业务端读取启用的分类，管理端维护（新增 / 改名 / 排序 / 停用 / 删除空分类）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from ..auth import require, require_any
from ..db import DbConnection, get_db, write_audit
from ..errors import conflict, not_found
from ..timeutil import now_str

router = APIRouter(prefix="/api", tags=["分类"])

CODE_PATTERN = r"^[A-Z][A-Z0-9_]{1,31}$"

can_browse = require_any("asset:read", "asset:write")
can_manage = require("category:manage")


class CategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=CODE_PATTERN, description="大写字母开头，仅大写字母、数字、下划线")
    name: str = Field(min_length=1, max_length=32)
    sortOrder: int = Field(0, ge=0, le=9999)


class CategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=32)
    sortOrder: int | None = Field(None, ge=0, le=9999)
    enabled: bool | None = None


def category_payload(row: dict, *, with_admin_fields: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": row["code"], "name": row["name"], "sortOrder": int(row["sort_order"])}
    if with_admin_fields:
        payload["enabled"] = bool(row["enabled"])
        payload["assetCount"] = int(row.get("asset_count") or 0)
        payload["createdAt"] = str(row["created_at"])
    return payload


def _load(conn: DbConnection, code: str) -> dict:
    row = conn.one(
        """
        SELECT c.*, (SELECT COUNT(*) FROM assets a WHERE a.category_code = c.code AND a.deleted_at IS NULL) AS asset_count
        FROM categories c WHERE c.code = ?
        """,
        (code,),
    )
    if row is None:
        raise not_found("分类不存在")
    return row


def ensure_category(conn: DbConnection, code: str) -> dict:
    """供入库 / 编辑素材时校验：分类必须存在且启用。"""
    row = conn.one("SELECT * FROM categories WHERE code = ? AND enabled = 1", (code,))
    if row is None:
        raise not_found("分类不存在或已停用")
    return row


@router.get("/categories", summary="启用中的分类（浏览、筛选、入库选择用）")
def list_categories(
    _: dict = Depends(can_browse),
    conn: DbConnection = Depends(get_db),
):
    rows = conn.all("SELECT * FROM categories WHERE enabled = 1 ORDER BY sort_order, id")
    return {"items": [category_payload(row) for row in rows]}


@router.get("/admin/categories", summary="分类管理列表（含停用分类与素材数）")
def admin_list_categories(
    includeDisabled: bool = Query(True),
    _: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    sql = """
        SELECT c.*, (SELECT COUNT(*) FROM assets a WHERE a.category_code = c.code AND a.deleted_at IS NULL) AS asset_count
        FROM categories c
    """
    if not includeDisabled:
        sql += " WHERE c.enabled = 1"
    rows = conn.all(sql + " ORDER BY c.sort_order, c.id")
    return {"items": [category_payload(row, with_admin_fields=True) for row in rows]}


@router.post("/admin/categories", status_code=201, summary="新增分类")
def create_category(
    payload: CategoryCreate,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    name = payload.name.strip()
    if conn.scalar("SELECT 1 FROM categories WHERE code = ?", (payload.code,)):
        raise conflict("分类编码已存在", "CATEGORY_EXISTS")
    if conn.scalar("SELECT 1 FROM categories WHERE name = ?", (name,)):
        raise conflict("分类名称已存在", "CATEGORY_NAME_EXISTS")
    conn.execute(
        "INSERT INTO categories (code, name, sort_order, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
        (payload.code, name, payload.sortOrder, now_str()),
    )
    write_audit(conn, action="CATEGORY_CREATE", operator=user, target_type="CATEGORY", target_id=payload.code, target_name=name)
    return category_payload(_load(conn, payload.code), with_admin_fields=True)


@router.put("/admin/categories/{code}", summary="修改分类名称、排序或启停")
def update_category(
    code: str,
    payload: CategoryUpdate,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
):
    current = _load(conn, code)
    changes: dict[str, Any] = {}
    if payload.name is not None and payload.name.strip() != current["name"]:
        name = payload.name.strip()
        if conn.scalar("SELECT 1 FROM categories WHERE name = ? AND code <> ?", (name, code)):
            raise conflict("分类名称已存在", "CATEGORY_NAME_EXISTS")
        changes["name"] = name
    if payload.sortOrder is not None and payload.sortOrder != int(current["sort_order"]):
        changes["sort_order"] = payload.sortOrder
    if payload.enabled is not None and payload.enabled != bool(current["enabled"]):
        changes["enabled"] = 1 if payload.enabled else 0
    if changes:
        assignments = ", ".join(f"{column} = ?" for column in changes)  # column names come from code, not input
        conn.execute(f"UPDATE categories SET {assignments} WHERE code = ?", (*changes.values(), code))
        before = {column: current[column] for column in changes}
        write_audit(
            conn,
            action="CATEGORY_UPDATE",
            operator=user,
            target_type="CATEGORY",
            target_id=code,
            target_name=changes.get("name", current["name"]),
            detail={"before": before, "after": changes},
        )
    return category_payload(_load(conn, code), with_admin_fields=True)


@router.delete("/admin/categories/{code}", status_code=204, summary="删除没有素材的分类")
def delete_category(
    code: str,
    user: dict = Depends(can_manage),
    conn: DbConnection = Depends(get_db),
) -> None:
    current = _load(conn, code)
    in_use = conn.scalar("SELECT COUNT(*) FROM assets WHERE category_code = ?", (code,)) or 0
    if in_use:
        raise conflict(f"该分类下仍有 {in_use} 个素材（含已删除记录），请改为停用", "CATEGORY_IN_USE")
    conn.execute("DELETE FROM categories WHERE code = ?", (code,))
    write_audit(conn, action="CATEGORY_DELETE", operator=user, target_type="CATEGORY", target_id=code, target_name=current["name"])
