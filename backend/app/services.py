"""Asset lifecycle, archive expansion, visibility and preview tickets."""

import hashlib
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from . import config
from .db import new_asset_id
from .errors import (
    ApiError,
    bad_request,
    conflict,
    forbidden,
    not_found,
    unavailable,
    unsupported_preview,
)
from .media import ArchiveUnsupported, extract_media, thumbnail_bytes
from .security import issue_ticket
from .timeutil import fmt, is_past, now_str, parse

CATEGORY_TYPES = {
    "IMAGE": {"IMAGE", "ARCHIVE"},
    "VIDEO": {"VIDEO", "ARCHIVE"},
    "COMPANY": {"IMAGE", "VIDEO", "ARCHIVE"},
    "CAMPAIGN": {"IMAGE", "VIDEO", "ARCHIVE"},
}


def relative_path(path: Path) -> str:
    return path.resolve().relative_to(config.DATA_DIR).as_posix()


def absolute_path(relative: str | None) -> Path | None:
    if not relative:
        return None
    candidate = (config.DATA_DIR / relative).resolve()
    try:
        candidate.relative_to(config.DATA_DIR)
    except ValueError:
        return None
    return candidate


def get_asset(conn: sqlite3.Connection, asset_id: str, *, include_deleted: bool = False) -> dict | None:
    sql = "SELECT * FROM assets WHERE asset_id = ?"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    row = conn.execute(sql, (asset_id,)).fetchone()
    return dict(row) if row else None


def get_parent(conn: sqlite3.Connection, asset: dict) -> dict | None:
    parent_id = asset.get("parent_id")
    if not parent_id:
        return None
    return get_asset(conn, parent_id, include_deleted=True)


def is_visible(conn: sqlite3.Connection, asset: dict, role: str) -> bool:
    if asset.get("deleted_at"):
        return False
    if role == "ADMIN":
        return True
    if role != "EMPLOYEE":
        return False
    if asset["status"] != "PUBLISHED":
        return False
    parent = get_parent(conn, asset)
    if parent is not None and (parent.get("deleted_at") or parent["status"] != "PUBLISHED"):
        return False
    if parent is None and asset.get("parent_id"):
        return False
    return True


def lookup_visible_asset(conn: sqlite3.Connection, asset_id: str, role: str) -> dict:
    asset = get_asset(conn, asset_id)
    if asset is None or not is_visible(conn, asset, role):
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    return asset


def ensure_material_session(conn: sqlite3.Connection, session_id: str, user: dict) -> dict:
    session = conn.execute(
        "SELECT * FROM upload_sessions WHERE id = ? AND user_id = ?",
        (session_id, user["user_id"]),
    ).fetchone()
    if session is None:
        raise not_found("上传会话不存在")
    return dict(session)


def insert_asset(
    conn: sqlite3.Connection,
    *,
    name: str,
    asset_type: str,
    category_code: str,
    mime_type: str,
    file_size: int,
    status: str,
    original_filename: str,
    file_path: str | None,
    sha256: str | None = None,
    task_id: str = "",
    parent_id: str | None = None,
    published_at: str | None = None,
    asset_id: str | None = None,
) -> dict:
    identity = asset_id or new_asset_id(conn)
    object_key = f"assets/{asset_type.lower()}/{identity}/{original_filename}"
    conn.execute(
        """
        INSERT INTO assets (
            asset_id, name, asset_type, category_code, mime_type, file_size,
            status, original_filename, published_at, task_id, parent_id,
            storage_provider, bucket, object_key, file_path, sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OSS', ?, ?, ?, ?, ?)
        """,
        (
            identity,
            name,
            asset_type,
            category_code,
            mime_type,
            max(1, file_size),
            status,
            original_filename,
            published_at,
            task_id or "",
            parent_id,
            config.BUCKET,
            object_key,
            file_path,
            sha256,
            now_str(),
        ),
    )
    row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (identity,)).fetchone()
    return dict(row)


def _archive_destination(asset_id: str, name: str, index: int) -> Path:
    safe = Path(name).name or f"media-{index}"
    directory = config.OBJECT_DIR / "assets" / asset_id.lower()
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{index:03d}-{safe}"


def expand_archive(
    conn: sqlite3.Connection,
    parent: dict,
    *,
    require_media: bool,
) -> list[dict]:
    if parent["asset_type"] != "ARCHIVE":
        return []
    source = absolute_path(parent.get("file_path"))
    if source is None or not source.exists():
        raise unavailable("存储文件不存在，无法解包")
    allowed = {"IMAGE", "VIDEO"} if parent["category_code"] in {"COMPANY", "CAMPAIGN"} else {parent["category_code"]}

    try:
        media = extract_media(source, parent["mime_type"], parent["original_filename"])
    except ArchiveUnsupported:
        return []
    except ApiError:
        raise
    except Exception as exc:
        raise bad_request("压缩包损坏或格式不正确") from exc

    temp_dir = media[0].path.parent if media else None
    try:
        unexpected = {item.asset_type for item in media} - allowed
        if unexpected:
            raise bad_request("压缩包内文件类型与分类不匹配")
        if not media and require_media:
            raise bad_request("压缩包中没有可预览的图片或视频")
        children: list[dict] = []
        for index, item in enumerate(media):
            child_id = new_asset_id(conn)
            destination = _archive_destination(child_id, item.filename, index)
            shutil.move(str(item.path), destination)
            child_category = item.asset_type if parent["category_code"] == "CAMPAIGN" else parent["category_code"]
            child = insert_asset(
                conn,
                asset_id=child_id,
                name=item.filename,
                asset_type=item.asset_type,
                category_code=child_category,
                mime_type=item.mime_type,
                file_size=item.size,
                status=parent["status"],
                original_filename=item.filename,
                file_path=relative_path(destination),
                task_id=parent["task_id"],
                parent_id=parent["asset_id"],
                published_at=parent["published_at"],
            )
            children.append(child)
        return children
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


def set_asset_status(
    conn: sqlite3.Connection,
    asset: dict,
    status: str,
    *,
    timestamp: str | None = None,
) -> dict:
    published_at = asset["published_at"]
    if status == "PUBLISHED":
        published_at = timestamp or now_str()
    conn.execute(
        "UPDATE assets SET status = ?, published_at = ? WHERE asset_id = ?",
        (status, published_at, asset["asset_id"]),
    )
    conn.execute(
        "UPDATE assets SET status = ?, published_at = ? WHERE parent_id = ? AND deleted_at IS NULL",
        (status, published_at, asset["asset_id"]),
    )
    row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (asset["asset_id"],)).fetchone()
    return dict(row)


def mark_asset_deleted(conn: sqlite3.Connection, asset: dict) -> None:
    conn.execute(
        "UPDATE assets SET status = 'DELETED', deleted_at = ? WHERE asset_id = ?",
        (now_str(), asset["asset_id"]),
    )
    conn.execute(
        "UPDATE assets SET status = 'DELETED', deleted_at = ? WHERE parent_id = ?",
        (now_str(), asset["asset_id"]),
    )
    for row in conn.execute(
        "SELECT file_path FROM assets WHERE asset_id = ? OR parent_id = ?",
        (asset["asset_id"], asset["asset_id"]),
    ).fetchall():
        path = absolute_path(row["file_path"])
        if path and path.exists():
            try:
                path.unlink()
            except OSError:
                pass


def ensure_download_allowed(conn: sqlite3.Connection, asset: dict, user: dict) -> None:
    if user["role"] == "REVIEW":
        raise forbidden()
    if user["role"] != "EMPLOYEE":
        return
    target = asset
    parent = get_parent(conn, asset)
    if parent is not None:
        target = parent
    task_id = (target.get("task_id") or "").strip()
    if not task_id:
        return
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        return
    if is_past(task["deadline_at"]):
        return
    claimed = conn.execute(
        "SELECT 1 FROM claims WHERE task_id = ? AND user_id = ?",
        (task_id, user["user_id"]),
    ).fetchone()
    if not claimed:
        raise forbidden("请先领取任务后再下载", "FORBIDDEN")


def preview_payload(conn: sqlite3.Connection, asset: dict, user: dict) -> dict[str, Any]:
    if asset["asset_type"] not in {"IMAGE", "VIDEO"}:
        raise unsupported_preview("压缩包不支持在线预览")
    if user["role"] == "REVIEW":
        raise forbidden()
    ticket = issue_ticket(conn, "preview", asset["asset_id"], user, config.PREVIEW_TTL_MINUTES)
    base = f"/api/previews/{ticket['token']}"
    return {
        "url": base,
        "thumbnailUrl": f"{base}?w=240",
        "expiresAt": ticket["expiresAt"],
        "filename": asset["original_filename"],
        "mimeType": asset["mime_type"],
        "fileSize": asset["file_size"],
    }


def preview_item_for(conn: sqlite3.Connection, asset_id: str, user: dict, *, admin: bool) -> dict[str, Any]:
    asset = get_asset(conn, asset_id)
    if asset is None:
        return {"assetId": asset_id, "error": {"code": "NOT_FOUND", "message": "素材不存在"}}
    if admin:
        allowed = True
    else:
        allowed = is_visible(conn, asset, user["role"])
        if not allowed:
            return {
                "assetId": asset_id,
                "error": {"code": "ASSET_NOT_AVAILABLE", "message": "素材不存在或已下架"},
            }
    if asset["asset_type"] == "ARCHIVE":
        return {
            "assetId": asset_id,
            "error": {"code": "PREVIEW_UNSUPPORTED", "message": "该文件类型不支持在线预览"},
        }
    if user["role"] == "REVIEW":
        return {"assetId": asset_id, "error": {"code": "FORBIDDEN", "message": "审核账号不能预览素材"}}
    payload = preview_payload(conn, asset, user)
    payload["assetId"] = asset_id
    return payload


def thumbnail_for(asset: dict, width: int) -> bytes:
    source = absolute_path(asset.get("file_path"))
    label = f"{asset['name']}（演示占位图）"
    if source is None or not source.exists():
        from .media import placeholder_jpeg

        return placeholder_jpeg(label, width=width, height=max(90, int(width * 0.75)))
    version = f"{asset['asset_id']}-{source.stat().st_mtime_ns}-{width}"
    key = hashlib.sha256(version.encode()).hexdigest()[:24]
    cache_path = config.CACHE_DIR / f"{key}.jpg"
    if cache_path.exists():
        return cache_path.read_bytes()
    data = thumbnail_bytes(source, asset["mime_type"], width, asset["name"])
    try:
        cache_path.write_bytes(data)
    except OSError:
        pass
    return data


def public_visible(conn: sqlite3.Connection, asset: dict) -> bool:
    if asset.get("deleted_at") or asset["status"] != "PUBLISHED":
        return False
    if asset.get("parent_id"):
        parent = get_parent(conn, asset)
        if parent is None or parent.get("deleted_at") or parent["status"] != "PUBLISHED":
            return False
    return True


def download_result(
    conn: sqlite3.Connection,
    asset: dict,
    user: dict,
    request_id: str,
) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT * FROM download_logs WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if existing is not None:
        if existing["user_id"] != user["user_id"] or existing["asset_id"] != asset["asset_id"]:
            raise conflict("同一请求标识不能改变操作内容")
    else:
        conn.execute(
            """
            INSERT INTO download_logs (
                asset_id, asset_name, user_id, display_name, store_name,
                request_id, storage_provider, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset["asset_id"],
                asset["name"],
                user["user_id"],
                user.get("display_name"),
                user.get("store_name"),
                request_id,
                asset.get("storage_provider") or "OSS",
                now_str(),
            ),
        )
    ticket = issue_ticket(conn, "download", asset["asset_id"], user, config.DOWNLOAD_TTL_MINUTES)
    return {
        "downloadMode": "PROXY",
        "url": f"/api/files/{ticket['token']}",
        "expiresAt": ticket["expiresAt"],
        "fileSize": asset["file_size"],
        "filename": asset["original_filename"],
        "mimeType": asset["mime_type"],
    }


def parse_deadline(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = parse(text)
    except ValueError as exc:
        raise bad_request("时间格式不正确") from exc
    return fmt(parsed) if parsed else None


def task_asset_for(conn: sqlite3.Connection, task: dict) -> dict | None:
    return get_asset(conn, task["asset_id"], include_deleted=True)
