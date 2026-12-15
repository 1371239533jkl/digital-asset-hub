"""Admin task publishing, detail, claims and deadlines."""

import sqlite3

from fastapi import APIRouter, Depends, Query

from .. import config
from ..db import add_operation, get_db
from ..errors import bad_request, conflict, not_found, unavailable
from ..schemas import DeadlineInput, TaskInput
from ..security import require_admin
from ..serializers import (
    claim_payload,
    clamp_page_size,
    page_result,
    task_detail_payload,
    task_payload,
)
from ..services import (
    ensure_material_session,
    expand_archive,
    get_asset,
    insert_asset,
    parse_deadline,
)
from ..timeutil import is_past, now, now_str, parse

router = APIRouter(prefix="/api/admin/tasks", tags=["任务管理"])


def _task_result(task: dict) -> dict:
    return {
        "taskId": str(task["id"]),
        "activityAssetId": task["asset_id"],
        "publishedAt": task["published_at"],
        "deadlineAt": task["deadline_at"],
        "expired": is_past(task["deadline_at"]),
    }


@router.get("", summary="管理任务及领取数量")
def list_tasks(
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    size = clamp_page_size(pageSize)
    rows = [dict(item) for item in conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()]
    text = (keyword or "").strip().lower()
    if text:
        rows = [item for item in rows if text in item["title"].lower()]
    items = [task_payload(conn, item, None) for item in rows]
    return page_result(items, page, size)


@router.post("", summary="发布任务及本次活动包")
def publish_task(
    payload: TaskInput,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    deadline_at = parse_deadline(payload.deadlineAt)
    if deadline_at is not None and parse(deadline_at) is not None and parse(deadline_at) <= now():
        raise bad_request("领取截止时间必须晚于当前时间")

    duplicate = conn.execute("SELECT * FROM tasks WHERE request_id = ?", (payload.requestId,)).fetchone()
    if duplicate is not None:
        task = dict(duplicate)
        if (
            task["title"] != payload.title.strip()
            or task["content"] != payload.content
            or (task["deadline_at"] or None) != (deadline_at or None)
        ):
            raise conflict("同一请求标识不能改变任务内容")
        return _task_result(task)

    session = ensure_material_session(conn, payload.uploadSessionId, admin)
    if session["purpose"] != "TASK_PACKAGE":
        raise bad_request("该上传会话不能用于发布任务")
    if session["status"] == "COMMITTED" and session.get("task_id"):
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (session["task_id"],)).fetchone()
        if task is not None:
            task = dict(task)
            if (
                task["request_id"] != payload.requestId
                or task["title"] != payload.title.strip()
                or task["content"] != payload.content
                or (task["deadline_at"] or None) != (deadline_at or None)
            ):
                raise conflict("同一上传会话不能改变任务内容")
            return _task_result(task)
    if session["status"] != "FILE_READY":
        raise conflict("上传会话尚未就绪", "UPLOAD_NOT_READY")
    if session["category_code"] != "CAMPAIGN" or session["asset_type"] != "ARCHIVE":
        raise bad_request("任务素材包必须使用活动分类的压缩包")

    source = (config.DATA_DIR / session["file_path"]).resolve() if session.get("file_path") else None
    if source is None or not source.exists():
        raise unavailable("存储文件不存在，请重新上传")

    published_at = now_str()
    cursor = conn.execute(
        """
        INSERT INTO tasks (title, content, published_at, deadline_at, asset_id, request_id, created_by, created_at)
        VALUES (?, ?, ?, ?, '', ?, ?, ?)
        """,
        (
            payload.title.strip(),
            payload.content,
            published_at,
            deadline_at,
            payload.requestId,
            admin["user_id"],
            published_at,
        ),
    )
    task_id = str(cursor.lastrowid)
    asset = insert_asset(
        conn,
        name=payload.title.strip(),
        asset_type="ARCHIVE",
        category_code="CAMPAIGN",
        mime_type=session["mime_type"],
        file_size=session["size"] or session["declared_size"],
        status="PUBLISHED",
        original_filename=session["filename"],
        file_path=session["file_path"],
        sha256=session.get("sha256"),
        task_id=task_id,
        published_at=published_at,
    )
    conn.execute("UPDATE tasks SET asset_id = ? WHERE id = ?", (asset["asset_id"], task_id))
    expand_archive(conn, asset, require_media=False)
    conn.execute(
        "UPDATE upload_sessions SET status = 'COMMITTED', asset_id = ?, task_id = ?, updated_at = ? WHERE id = ?",
        (asset["asset_id"], task_id, now_str(), session["id"]),
    )
    add_operation(
        conn,
        action="TASK_PUBLISH",
        operator=admin,
        target_type="TASK",
        target_id=task_id,
        target_name=payload.title.strip(),
        after_state="PUBLISHED",
        locator={"bucket": asset["bucket"], "objectKey": asset["object_key"]},
    )
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _task_result(dict(task))


@router.get("/{task_id}", summary="管理任务详情")
def task_detail(
    task_id: str,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise not_found("任务不存在")
    task = dict(task)
    asset = get_asset(conn, task["asset_id"], include_deleted=True)
    if asset is None:
        raise not_found("任务活动包不存在")
    return task_detail_payload(conn, task, asset, admin=True, user_id=admin["user_id"])


@router.get("/{task_id}/claims", summary="任务领取明细")
def task_claims(
    task_id: str,
    page: int = Query(1, ge=1, le=1_000_000),
    pageSize: int = Query(20, ge=1, le=1_000_000),
    keyword: str | None = None,
    _: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    task = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise not_found("任务不存在")
    size = clamp_page_size(pageSize)
    rows = [
        dict(item)
        for item in conn.execute(
            "SELECT * FROM claims WHERE task_id = ? ORDER BY claimed_at ASC",
            (task_id,),
        ).fetchall()
    ]
    text = (keyword or "").strip().lower()
    if text:
        rows = [
            item
            for item in rows
            if text in (item.get("display_name") or "").lower()
            or text in (item.get("store_name") or "").lower()
        ]
    items = [claim_payload(item) for item in rows]
    return page_result(items, page, size)


@router.put("/{task_id}/deadline", summary="设置已有任务的截止时间")
def set_deadline(
    task_id: str,
    payload: DeadlineInput,
    admin: dict = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task_row is None:
        raise not_found("任务不存在")
    task = dict(task_row)
    deadline_at = parse_deadline(payload.deadlineAt)
    if deadline_at is not None and parse(deadline_at) is not None:
        if parse(deadline_at) <= parse(task["published_at"]):
            raise bad_request("领取截止时间必须晚于任务发布时间")
    changed = deadline_at != task["deadline_at"]
    conn.execute("UPDATE tasks SET deadline_at = ? WHERE id = ?", (deadline_at, task_id))
    if changed:
        add_operation(
            conn,
            action="TASK_DEADLINE",
            operator=admin,
            target_type="TASK",
            target_id=task_id,
            target_name=task["title"],
            before_state=task["deadline_at"] or "",
            after_state=deadline_at or "",
        )
    task["deadline_at"] = deadline_at
    return task_payload(conn, task, None)
