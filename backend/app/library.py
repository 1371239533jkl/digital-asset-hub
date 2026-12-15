"""员工端素材浏览、预览与下载（M3 浏览 + M7 下载留痕）。

- 浏览：只看已上架、未删除的顶层素材；有 ``asset:write`` 的管理员可预览任意未删除素材（审核草稿用）。
- 预览：``PREVIEW`` 票据在有效期内可多次使用（视频拖动进度条会发 Range 请求），支持缩略图。
- 下载：``DOWNLOAD`` 票据短时、一次性、绑定用户；``GET /api/files/{ticket}`` 代理下载，每次写 ``download_logs``。
- 票据被使用时重新校验：账号仍启用、密码版本未变（在 ``consume_ticket`` 里）、仍有权限、素材仍可见、任务仍有效。
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote

from . import assets, config, context, media
from .auth import consume_ticket, has_permission, issue_ticket
from .db import DbConnection, paginate
from .errors import (
    ApiError,
    bad_request,
    forbidden,
    not_found,
    unavailable,
    unsupported_preview,
)
from .storage import get_storage
from .timeutil import fmt, now, now_str, parse

THUMB_WIDTHS = (120, 240, 480, 720)
DEFAULT_THUMB_WIDTH = 480
MAX_PREVIEW_BATCH = 100
PREVIEWABLE = ("IMAGE", "VIDEO")

_PUBLIC_KEYS = (
    "assetId", "name", "description", "assetType", "categoryCode", "categoryName", "mimeType",
    "fileSize", "originalFilename", "width", "height", "durationMs", "tags", "publishedAt", "updatedAt",
)
# 文件响应一律禁止嗅探、禁止执行脚本（防止上传的 SVG/HTML 在本域下运行）
_FILE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; sandbox",
}


@dataclass
class FileReply:
    """与框架无关的文件响应；``body`` 为 bytes 或惰性的字节块迭代器（HEAD 时不会被读取）。"""

    status: int
    media_type: str
    body: bytes | Iterator[bytes]
    headers: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------- visibility


def _not_available() -> ApiError:
    return not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")


def _is_manager(user: dict) -> bool:
    return has_permission(user, "asset:write")


def visible_asset(conn: DbConnection, user: dict, asset_id: str) -> dict:
    """该用户此刻能看到的素材行；看不到时一律返回同一个 404，不区分“不存在”和“未上架”。"""
    row = conn.one(f"{assets._SELECT} WHERE a.asset_id = ? AND a.deleted_at IS NULL", (asset_id,))
    if row is None:
        raise _not_available()
    if _is_manager(user):
        return row
    if row["status"] != "PUBLISHED" or row.get("parent_id") or not has_permission(user, "asset:read"):
        raise _not_available()
    return row


def public_payload(full: dict[str, Any]) -> dict[str, Any]:
    payload = {key: full.get(key) for key in _PUBLIC_KEYS}
    payload["previewable"] = full.get("assetType") in PREVIEWABLE
    return payload


def _payload(conn: DbConnection, user: dict, row: dict) -> dict[str, Any]:
    full = assets.asset_payload(row, assets.load_tags(conn, [row["asset_id"]])[row["asset_id"]])
    if _is_manager(user):
        full["previewable"] = full["assetType"] in PREVIEWABLE
        return full
    return public_payload(full)


# ---------------------------------------------------------------- browse


def browse(
    conn: DbConnection,
    *,
    page: int,
    page_size: int,
    keyword: str | None = None,
    category_code: str | None = None,
    asset_type: str | None = None,
    tag: str | None = None,
    sort: str = "createdAt",
) -> dict[str, Any]:
    result = assets.list_assets(
        conn,
        page=page,
        page_size=page_size,
        keyword=keyword,
        category_code=category_code,
        asset_type=asset_type,
        status="PUBLISHED",
        tag=tag,
        sort=sort,
    )
    result["items"] = [public_payload(item) for item in result["items"]]
    return result


def detail(conn: DbConnection, user: dict, asset_id: str) -> dict[str, Any]:
    return _payload(conn, user, visible_asset(conn, user, asset_id))


# ---------------------------------------------------------------- tickets


def _preview_item(conn: DbConnection, user: dict, row: dict) -> dict[str, Any]:
    token, expires_at = issue_ticket(conn, user, "PREVIEW", asset_id=row["asset_id"])
    base = f"/api/previews/{token}"
    previewable = row["asset_type"] in PREVIEWABLE
    return {
        "assetId": row["asset_id"],
        "previewable": previewable,
        "url": base if previewable else None,
        "thumbnailUrl": f"{base}?w={DEFAULT_THUMB_WIDTH}",
        "thumbnailWidths": list(THUMB_WIDTHS),
        "expiresAt": expires_at,
    }


def preview_ticket(conn: DbConnection, user: dict, asset_id: str) -> dict[str, Any]:
    return _preview_item(conn, user, visible_asset(conn, user, asset_id))


def preview_tickets(conn: DbConnection, user: dict, asset_ids: list[str]) -> dict[str, Any]:
    """列表页一次取多张缩略图；每项单独成功或失败。"""
    unique = list(dict.fromkeys(asset_ids))
    if len(unique) > MAX_PREVIEW_BATCH:
        raise bad_request(f"一次最多 {MAX_PREVIEW_BATCH} 个素材", "BATCH_TOO_LARGE")
    items = []
    for asset_id in unique:
        try:
            items.append(_preview_item(conn, user, visible_asset(conn, user, asset_id)))
        except ApiError as exc:
            items.append({"assetId": asset_id, "error": {"code": exc.code, "message": exc.message}})
    return {"items": items}


def _check_task(conn: DbConnection, user: dict, task_id: str, asset_id: str) -> None:
    """按任务下载时：任务已发布、未截止、本门店可见，且素材在任务里。"""
    task = conn.one("SELECT task_id, status, store_scope, deadline_at FROM tasks WHERE task_id = ?", (task_id,))
    if task is None or task["status"] != "PUBLISHED":
        raise not_found("任务不存在或未发布", "TASK_NOT_AVAILABLE")
    deadline = parse(task["deadline_at"])
    if deadline is not None and deadline <= now():
        raise ApiError(409, "TASK_ENDED", "任务已截止")
    if task["store_scope"] != "ALL" and not _is_manager(user):
        store = user.get("store_code")
        if not store or not conn.scalar(
            "SELECT 1 FROM task_stores WHERE task_id = ? AND store_code = ?", (task_id, store)
        ):
            raise not_found("任务不存在或未发布", "TASK_NOT_AVAILABLE")
    if not conn.scalar("SELECT 1 FROM task_assets WHERE task_id = ? AND asset_id = ?", (task_id, asset_id)):
        raise bad_request("该素材不在此任务中", "ASSET_NOT_IN_TASK")


def download_ticket(conn: DbConnection, user: dict, asset_id: str, task_id: str | None = None) -> dict[str, Any]:
    row = visible_asset(conn, user, asset_id)
    if task_id:
        _check_task(conn, user, task_id, asset_id)
    token, expires_at = issue_ticket(conn, user, "DOWNLOAD", asset_id=asset_id, task_id=task_id or None)
    return {
        "assetId": asset_id,
        "taskId": task_id or None,
        "url": f"/api/files/{token}",
        "filename": row["original_filename"],
        "fileSize": int(row["file_size"]),
        "expiresAt": expires_at,
    }


# ---------------------------------------------------------------- file serving


def _disposition(kind: str, filename: str) -> str:
    """``filename`` 给老客户端一个 ASCII 兜底名（保留扩展名），``filename*`` 带完整的 UTF-8 原名。"""
    stem, ext = os.path.splitext(filename)
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:16]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "download"
    fallback = f"{stem}.{ext}" if ext else stem
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def _object_size(key: str) -> int:
    try:
        return get_storage().size(key)
    except Exception as exc:  # missing object or storage outage look the same to the client
        raise unavailable("素材文件不存在或存储暂不可用") from exc


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """单段 ``bytes=`` Range。返回闭区间；``None`` 表示无法满足（416）；格式不对抛 ValueError（按 RFC 忽略 Range）。"""
    match = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", header)
    if match is None or (not match[1] and not match[2]):
        raise ValueError("malformed range")
    if not match[1]:
        suffix = int(match[2])
        if suffix == 0 or size == 0:
            return None
        return max(0, size - suffix), size - 1
    start = int(match[1])
    if match[2] and int(match[2]) < start:  # 显式给出的结束位置在起始位置之前：语法错误
        raise ValueError("malformed range")
    if start >= size:  # 起始位置超出文件（含 bytes=<size>-）：416
        return None
    end = int(match[2]) if match[2] else size - 1
    return start, min(end, size - 1)


def thumbnail(row: dict, width: int) -> bytes:
    """缩略图缓存在本地 ``CACHE_DIR/thumbs``；文件名带 sha256 前缀，文件变了自然失效。"""
    cache = config.CACHE_DIR / "thumbs" / f"{row['asset_id']}_{row['sha256'][:16]}_{width}.jpg"
    if cache.is_file():
        return cache.read_bytes()
    if row["asset_type"] not in PREVIEWABLE:  # 压缩包不必拉原文件，直接给占位图
        data = media.placeholder_jpeg(row["name"], width=width, height=max(width * 3 // 4, 1))
    else:
        try:
            with get_storage().local_copy(row["storage_key"]) as path:
                data = media.thumbnail_bytes(path, row["mime_type"], width, row["name"])
        except Exception as exc:
            raise unavailable("素材文件不存在或存储暂不可用") from exc
    cache.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cache.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, cache)
    except OSError:
        pass  # 缓存写失败不影响本次响应
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return data


def serve_preview(
    conn: DbConnection, token: str, *, width: int | None, range_header: str | None, if_range: str | None
) -> FileReply:
    ticket = consume_ticket(conn, token, "PREVIEW")
    row = visible_asset(conn, ticket["owner"], ticket["asset_id"])
    conn.commit()  # 结束只读事务，流式传输期间不占着事务
    cache_headers = {**_FILE_HEADERS, "Cache-Control": "private, max-age=600"}
    if width is not None:
        if width not in THUMB_WIDTHS:
            raise bad_request("缩略图宽度仅支持 " + "、".join(map(str, THUMB_WIDTHS)), "VALIDATION_ERROR")
        data = thumbnail(row, width)
        return FileReply(200, "image/jpeg", data, {**cache_headers, "Content-Length": str(len(data))})
    if row["asset_type"] not in PREVIEWABLE:
        raise unsupported_preview()
    key, mime = row["storage_key"], row["mime_type"]
    size = _object_size(key)
    etag = f'"{row["sha256"]}"'
    base = {
        **cache_headers,
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Content-Disposition": _disposition("inline", row["original_filename"]),
    }
    if range_header and (not if_range or if_range.strip() == etag):
        try:
            span: tuple[int, int] | None = parse_range(range_header, size)
            malformed = False
        except ValueError:  # RFC 9110：格式不对的 Range 直接忽略，返回整个文件
            span, malformed = None, True
        if not malformed:
            if span is None:
                return FileReply(416, mime, b"", {**base, "Content-Range": f"bytes */{size}", "Content-Length": "0"})
            start, end = span
            return FileReply(
                206,
                mime,
                get_storage().iter_range(key, start, end),
                {**base, "Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)},
            )
    return FileReply(200, mime, get_storage().iter_range(key), {**base, "Content-Length": str(size)})


def serve_download(conn: DbConnection, token: str) -> FileReply:
    ticket = consume_ticket(conn, token, "DOWNLOAD")  # 一次性：已在这里烧掉并提交
    owner = ticket["owner"]
    if not has_permission(owner, "asset:download"):
        raise forbidden("缺少权限：asset:download", "PERMISSION_DENIED")
    row = visible_asset(conn, owner, ticket["asset_id"])
    if ticket.get("task_id"):
        _check_task(conn, owner, ticket["task_id"], row["asset_id"])
    key = row["storage_key"]
    size = _object_size(key)
    conn.execute(
        """
        INSERT INTO download_logs (asset_id, asset_name, task_id, user_id, user_name, store_code, ip, user_agent, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["asset_id"],
            row["name"][:200],
            ticket.get("task_id"),
            owner["user_id"],
            (owner.get("display_name") or owner.get("username") or "")[:64],
            owner.get("store_code"),
            context.client_ip.get()[:64],
            context.user_agent.get()[:255],
            now_str(),
        ),
    )
    conn.commit()  # 留痕先落库，再开始传文件
    headers = {
        **_FILE_HEADERS,
        "Cache-Control": "private, no-store",
        "Content-Disposition": _disposition("attachment", row["original_filename"]),
        "Content-Length": str(size),
    }
    return FileReply(200, row["mime_type"], get_storage().iter_range(key), headers)


# ---------------------------------------------------------------- my downloads


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    return fmt(value) if isinstance(value, datetime) else str(value)


def my_downloads(conn: DbConnection, user: dict, *, page: int, page_size: int) -> dict[str, Any]:
    result = paginate(
        conn,
        """
        SELECT d.id, d.asset_id, d.asset_name, d.task_id, d.created_at,
               a.asset_type, a.mime_type, a.file_size, a.original_filename,
               a.status AS asset_status, a.deleted_at AS asset_deleted_at
        FROM download_logs d LEFT JOIN assets a ON a.asset_id = d.asset_id
        WHERE d.user_id = ?
        """,
        [user["user_id"]],
        page=page,
        page_size=page_size,
        order_by="d.id DESC",
    )
    result["items"] = [
        {
            "id": int(row["id"]),
            "assetId": row["asset_id"],
            "assetName": row["asset_name"],
            "taskId": row["task_id"],
            "filename": row.get("original_filename"),
            "assetType": row.get("asset_type"),
            "mimeType": row.get("mime_type"),
            "fileSize": None if row.get("file_size") is None else int(row["file_size"]),
            "available": row.get("asset_status") == "PUBLISHED" and row.get("asset_deleted_at") is None,
            "downloadedAt": _stamp(row["created_at"]),
        }
        for row in result["items"]
    ]
    return result
