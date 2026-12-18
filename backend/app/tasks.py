"""M7 任务（活动包）业务逻辑：创建/编辑/发布/结束、素材挂载、门店范围、领取与 ZIP 流。

任务生命周期：DRAFT → PUBLISHED → ENDED。
- DRAFT：管理员草稿，员工不可见；可增删素材与门店范围。
- PUBLISHED：员工可见可领取；不可再增删素材，可修改截止时间。
- ENDED：已手动结束或超过截止时间；员工不可见。

ZIP 下载：领取任务后，服务端逐文件写 ZIP，以 Transfer-Encoding: chunked 流式返回。
"""

from __future__ import annotations

import io
import logging
import zipfile
from typing import Any

from .auth import has_permission
from .db import DbConnection, new_task_id, placeholders, write_audit
from .errors import bad_request, conflict, forbidden, not_found
from .storage import get_storage
from .timeutil import now, now_str, parse

logger = logging.getLogger("assethub.tasks")

TASK_STATUSES = ("DRAFT", "PUBLISHED", "ENDED")
STORE_SCOPES = ("ALL", "SPECIFIC")

# ---------------------------------------------------------------- task payload helpers


def _task_assets(conn: DbConnection, task_id: str) -> list[dict]:
    rows = conn.all(
        """
        SELECT a.asset_id, a.name, a.asset_type, a.mime_type, a.file_size, a.status, ta.sort_order
        FROM task_assets ta
        JOIN assets a ON a.asset_id = ta.asset_id
        WHERE ta.task_id = ?
        ORDER BY ta.sort_order ASC, ta.asset_id ASC
        """,
        (task_id,),
    )
    return [
        {
            "assetId": r["asset_id"],
            "name": r["name"],
            "assetType": r["asset_type"],
            "mimeType": r["mime_type"],
            "fileSize": r["file_size"],
            "assetStatus": r["status"],
            "sortOrder": r["sort_order"],
        }
        for r in rows
    ]


def _task_stores(conn: DbConnection, task_id: str) -> list[str]:
    return [r["store_code"] for r in conn.all("SELECT store_code FROM task_stores WHERE task_id = ?", (task_id,))]


def task_payload(conn: DbConnection, task: dict, *, include_assets: bool = False) -> dict[str, Any]:
    claim_count = int(conn.scalar("SELECT COUNT(*) FROM claims WHERE task_id = ?", (task["task_id"],)) or 0)
    payload: dict[str, Any] = {
        # id 是前端历史字段别名，taskId 是新字段
        "id": task["task_id"],
        "taskId": task["task_id"],
        "title": task["title"],
        "content": task["content"],
        "status": task["status"],
        "storeScope": task["store_scope"],
        "publishedAt": task["published_at"],
        "deadlineAt": task["deadline_at"],
        "createdAt": task["created_at"],
        "claimCount": claim_count,
    }
    if include_assets:
        payload["assets"] = _task_assets(conn, task["task_id"])
        payload["stores"] = _task_stores(conn, task["task_id"])
    return payload


def _require_task(conn: DbConnection, task_id: str) -> dict:
    row = conn.one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    if row is None:
        raise not_found("任务不存在", "TASK_NOT_FOUND")
    return dict(row)


# ---------------------------------------------------------------- admin CRUD


def create_task(conn: DbConnection, user: dict, *, title: str, content: str) -> dict[str, Any]:
    task_id = new_task_id(conn)
    conn.execute(
        """
        INSERT INTO tasks (task_id, title, content, status, store_scope, created_by, created_at, updated_at)
        VALUES (?, ?, ?, 'DRAFT', 'ALL', ?, ?, ?)
        """,
        (task_id, title.strip(), content.strip(), user["user_id"], now_str(), now_str()),
    )
    write_audit(
        conn, action="TASK_CREATE", operator=user,
        target_type="TASK", target_id=task_id,
        detail={"title": title},
        result="SUCCESS", error_code=None,
    )
    return _require_task(conn, task_id)


def update_task(
    conn: DbConnection,
    user: dict,
    task_id: str,
    *,
    title: str | None = None,
    content: str | None = None,
    deadline_at: str | None = ...,  # type: ignore[assignment]
    store_scope: str | None = None,
) -> dict[str, Any]:
    task = _require_task(conn, task_id)
    if task["status"] == "ENDED":
        raise bad_request("任务已结束，不可编辑", "TASK_ENDED")
    sets: list[str] = ["updated_at = ?"]
    params: list[Any] = [now_str()]
    if title is not None:
        sets.append("title = ?")
        params.append(title.strip())
    if content is not None:
        sets.append("content = ?")
        params.append(content.strip())
    if deadline_at is not ...:  # explicit None clears the deadline
        if deadline_at is not None:
            dt = parse(deadline_at)
            if dt is None or dt <= now():
                raise bad_request("截止时间必须是未来的合法时间", "VALIDATION_ERROR")
        sets.append("deadline_at = ?")
        params.append(deadline_at)
    if store_scope is not None:
        if store_scope not in STORE_SCOPES:
            raise bad_request("storeScope 只能是 ALL 或 SPECIFIC", "VALIDATION_ERROR")
        if task["status"] == "PUBLISHED":
            raise bad_request("任务发布后不可修改门店范围", "TASK_PUBLISHED")
        sets.append("store_scope = ?")
        params.append(store_scope)
    params.append(task_id)
    conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id = ?", params)
    return _require_task(conn, task_id)


def set_task_assets(conn: DbConnection, user: dict, task_id: str, asset_ids: list[str]) -> dict[str, Any]:
    """替换任务的素材列表（DRAFT 阶段）。"""
    task = _require_task(conn, task_id)
    if task["status"] != "DRAFT":
        raise bad_request("只有草稿任务可以修改素材", "TASK_NOT_DRAFT")
    # 检查所有素材存在且未删除
    if asset_ids:
        marks = placeholders(len(asset_ids))
        found = {
            r["asset_id"]
            for r in conn.all(
                f"SELECT asset_id FROM assets WHERE asset_id IN ({marks}) AND deleted_at IS NULL",
                asset_ids,
            )
        }
        missing = [aid for aid in asset_ids if aid not in found]
        if missing:
            raise bad_request(f"素材不存在：{missing[0]}", "ASSET_NOT_FOUND")
    conn.execute("DELETE FROM task_assets WHERE task_id = ?", (task_id,))
    if asset_ids:
        conn.executemany(
            "INSERT INTO task_assets (task_id, asset_id, sort_order) VALUES (?, ?, ?)",
            [(task_id, aid, i) for i, aid in enumerate(asset_ids)],
        )
    conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (now_str(), task_id))
    return {"taskId": task_id, "assetCount": len(asset_ids)}


def set_task_stores(conn: DbConnection, user: dict, task_id: str, store_codes: list[str]) -> dict[str, Any]:
    """替换 SPECIFIC 范围任务的指定门店列表（DRAFT 阶段）。"""
    task = _require_task(conn, task_id)
    if task["status"] != "DRAFT":
        raise bad_request("只有草稿任务可以修改门店范围", "TASK_NOT_DRAFT")
    if task["store_scope"] != "SPECIFIC":
        raise bad_request("任务门店范围不是 SPECIFIC", "WRONG_SCOPE")
    conn.execute("DELETE FROM task_stores WHERE task_id = ?", (task_id,))
    if store_codes:
        conn.executemany(
            "INSERT INTO task_stores (task_id, store_code) VALUES (?, ?)",
            [(task_id, s) for s in store_codes],
        )
    conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (now_str(), task_id))
    return {"taskId": task_id, "storeCount": len(store_codes)}


def publish_task(conn: DbConnection, user: dict, task_id: str) -> dict[str, Any]:
    task = _require_task(conn, task_id)
    if task["status"] != "DRAFT":
        raise conflict(f"任务当前状态为 {task['status']}，不可发布", "WRONG_STATUS")
    asset_count = int(conn.scalar("SELECT COUNT(*) FROM task_assets WHERE task_id = ?", (task_id,)) or 0)
    if asset_count == 0:
        raise bad_request("任务没有绑定素材，不可发布", "NO_ASSETS")
    conn.execute(
        "UPDATE tasks SET status = 'PUBLISHED', published_at = ?, updated_at = ? WHERE task_id = ?",
        (now_str(), now_str(), task_id),
    )
    write_audit(
        conn, action="TASK_PUBLISH", operator=user,
        target_type="TASK", target_id=task_id,
        detail={"title": task["title"]},
        result="SUCCESS", error_code=None,
    )
    return _require_task(conn, task_id)


def end_task(conn: DbConnection, user: dict, task_id: str) -> dict[str, Any]:
    task = _require_task(conn, task_id)
    if task["status"] not in ("DRAFT", "PUBLISHED"):
        raise conflict("任务已结束", "TASK_ENDED")
    conn.execute(
        "UPDATE tasks SET status = 'ENDED', updated_at = ? WHERE task_id = ?",
        (now_str(), task_id),
    )
    write_audit(
        conn, action="TASK_END", operator=user,
        target_type="TASK", target_id=task_id,
        detail={"title": task["title"]},
        result="SUCCESS", error_code=None,
    )
    return _require_task(conn, task_id)


def task_claims(conn: DbConnection, task_id: str, *, page: int, page_size: int) -> dict[str, Any]:
    _require_task(conn, task_id)
    total = int(conn.scalar("SELECT COUNT(*) FROM claims WHERE task_id = ?", (task_id,)) or 0)
    rows = conn.all(
        """
        SELECT c.*, u.display_name, u.username, u.store_code AS user_store
        FROM claims c
        LEFT JOIN users u ON u.user_id = c.user_id
        WHERE c.task_id = ?
        ORDER BY c.claimed_at DESC
        LIMIT ? OFFSET ?
        """,
        (task_id, page_size, (page - 1) * page_size),
    )
    return {
        "taskId": task_id,
        "total": total,
        "page": page,
        "pageSize": page_size,
        "items": [
            {
                "userId": r["user_id"],
                "displayName": r["display_name"] or r["username"],
                "storeCode": r["store_code"] or r["user_store"],
                "claimedAt": r["claimed_at"],
            }
            for r in rows
        ],
    }


def task_claim_stats(conn: DbConnection, task_id: str) -> dict[str, Any]:
    """按门店统计领取人数，用于任务领取率大屏。"""
    _require_task(conn, task_id)
    rows = conn.all(
        """
        SELECT store_code, COUNT(*) AS cnt
        FROM claims
        WHERE task_id = ?
        GROUP BY store_code
        ORDER BY cnt DESC
        """,
        (task_id,),
    )
    return {
        "taskId": task_id,
        "byStore": [{"storeCode": r["store_code"] or "", "count": r["cnt"]} for r in rows],
    }


# ---------------------------------------------------------------- staff task browsing


def _task_visible_to(task: dict, user: dict, conn: DbConnection) -> bool:
    if task["status"] != "PUBLISHED":
        return False
    deadline = parse(task["deadline_at"])
    if deadline is not None and deadline <= now():
        return False
    if task["store_scope"] == "ALL":
        return True
    store = user.get("store_code")
    if not store:
        return False
    return bool(conn.scalar(
        "SELECT 1 FROM task_stores WHERE task_id = ? AND store_code = ?",
        (task["task_id"], store),
    ))


def _claim_status(conn: DbConnection, task_id: str, user_id: str) -> str:
    return "CLAIMED" if conn.scalar(
        "SELECT 1 FROM claims WHERE task_id = ? AND user_id = ?", (task_id, user_id)
    ) else "UNCLAIMED"


def list_staff_tasks(
    conn: DbConnection,
    user: dict,
    *,
    page: int,
    page_size: int,
    keyword: str | None = None,
    claim_status: str | None = None,
) -> dict[str, Any]:
    rows = conn.all("SELECT * FROM tasks WHERE status = 'PUBLISHED' ORDER BY published_at DESC, task_id DESC")
    # filter by scope and deadline
    rows = [r for r in rows if _task_visible_to(dict(r), user, conn)]
    if keyword:
        kw = keyword.strip().lower()
        rows = [r for r in rows if kw in str(r["title"]).lower() or kw in str(r["content"]).lower()]
    if claim_status == "CLAIMED":
        rows = [r for r in rows if _claim_status(conn, r["task_id"], user["user_id"]) == "CLAIMED"]
    elif claim_status == "UNCLAIMED":
        rows = [r for r in rows if _claim_status(conn, r["task_id"], user["user_id"]) == "UNCLAIMED"]
    total = len(rows)
    page_rows = rows[(page - 1) * page_size : page * page_size]
    items = []
    for r in page_rows:
        status = _claim_status(conn, r["task_id"], user["user_id"])
        claimed_row = conn.one(
            "SELECT claimed_at FROM claims WHERE task_id = ? AND user_id = ?",
            (r["task_id"], user["user_id"]),
        )
        items.append({
            "id": r["task_id"],
            "taskId": r["task_id"],
            "title": r["title"],
            "content": r["content"],
            "status": r["status"],
            "publishedAt": r["published_at"],
            "deadlineAt": r["deadline_at"],
            "claimStatus": status,
            "claimed": status == "CLAIMED",
            "claimedAt": claimed_row["claimed_at"] if claimed_row else None,
            "assetCount": int(conn.scalar("SELECT COUNT(*) FROM task_assets WHERE task_id = ?", (r["task_id"],)) or 0),
        })
    return {"items": items, "total": total, "page": page, "pageSize": page_size}


def staff_task_detail(conn: DbConnection, user: dict, task_id: str) -> dict[str, Any]:
    task = _require_task(conn, task_id)
    if not _task_visible_to(task, user, conn) and not has_permission(user, "task:manage"):
        raise not_found("任务不存在或已下架", "TASK_NOT_AVAILABLE")
    status = _claim_status(conn, task_id, user["user_id"])
    claimed_row = conn.one(
        "SELECT claimed_at FROM claims WHERE task_id = ? AND user_id = ?",
        (task_id, user["user_id"]),
    )
    return {
        **task_payload(conn, task, include_assets=True),
        "claimStatus": status,
        "claimed": status == "CLAIMED",
        "claimedAt": claimed_row["claimed_at"] if claimed_row else None,
    }


def claim_task(conn: DbConnection, user: dict, task_id: str) -> dict[str, Any]:
    task = _require_task(conn, task_id)
    if not _task_visible_to(task, user, conn):
        raise not_found("任务不存在或已截止", "TASK_NOT_AVAILABLE")
    if not has_permission(user, "task:claim"):
        raise forbidden("缺少权限：task:claim", "PERMISSION_DENIED")
    if conn.scalar("SELECT 1 FROM claims WHERE task_id = ? AND user_id = ?", (task_id, user["user_id"])):
        # 幂等：已领取时返回当前状态，不报错
        claimed_row = conn.one(
            "SELECT claimed_at FROM claims WHERE task_id = ? AND user_id = ?",
            (task_id, user["user_id"]),
        )
        return {"taskId": task_id, "id": task_id, "claimStatus": "CLAIMED", "claimed": True, "claimedAt": claimed_row["claimed_at"]}
    conn.execute(
        "INSERT INTO claims (task_id, user_id, store_code, claimed_at) VALUES (?, ?, ?, ?)",
        (task_id, user["user_id"], user.get("store_code"), now_str()),
    )
    write_audit(
        conn, action="TASK_CLAIM", operator=user,
        target_type="TASK", target_id=task_id,
        detail={"title": task["title"]},
        result="SUCCESS", error_code=None,
    )
    return {"taskId": task_id, "id": task_id, "claimStatus": "CLAIMED", "claimed": True, "claimedAt": now_str()}


# ---------------------------------------------------------------- ZIP streaming


def iter_task_zip(conn: DbConnection, task_id: str) -> bytes:
    """把任务所有素材打成 ZIP 一次性返回（适合文件数不多的场景）。

    大型素材建议改为逐文件流；此处用 BytesIO 满足毕设规模需求。
    """
    asset_rows = conn.all(
        """
        SELECT a.asset_id, a.name, a.storage_key, a.original_filename, a.mime_type
        FROM task_assets ta
        JOIN assets a ON a.asset_id = ta.asset_id
        WHERE ta.task_id = ? AND a.deleted_at IS NULL
        ORDER BY ta.sort_order ASC, ta.asset_id ASC
        """,
        (task_id,),
    )
    buf = io.BytesIO()
    seen_names: dict[str, int] = {}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        storage = get_storage()
        for row in asset_rows:
            fname = row["original_filename"] or f"{row['asset_id']}.bin"
            # deduplicate: a.txt → a_1.txt, a_2.txt
            if fname in seen_names:
                seen_names[fname] += 1
                stem, _, ext = fname.rpartition(".")
                fname = f"{stem}_{seen_names[fname]}.{ext}" if stem else f"{fname}_{seen_names[fname]}"
            else:
                seen_names[fname] = 0
            try:
                data = storage.read_bytes(row["storage_key"])
                zf.writestr(fname, data)
            except OSError:
                logger.warning("skip asset %s in zip: storage read failed", row["asset_id"])
    return buf.getvalue()
