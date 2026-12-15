"""Ticket-protected file download and image/video preview."""

import sqlite3
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse

from ..db import get_db
from ..errors import bad_request, not_found, unavailable, unsupported_preview
from ..security import load_ticket
from ..services import absolute_path, get_asset, public_visible, thumbnail_for

router = APIRouter(prefix="/api", tags=["文件票据"])

THUMB_WIDTHS = {120, 240, 480, 720}
CHUNK = 1024 * 1024


def _content_disposition(kind: str, filename: str) -> str:
    return f"{kind}; filename*=UTF-8''{quote(filename)}"


def _stream(path: Path, start: int, length: int):
    remaining = length
    with open(path, "rb") as handle:
        handle.seek(start)
        while remaining > 0:
            block = handle.read(min(CHUNK, remaining))
            if not block:
                break
            remaining -= len(block)
            yield block


def _visible_for_ticket(conn: sqlite3.Connection, asset_id: str, user: dict, kind: str) -> dict:
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    if kind == "download":
        # A download ticket dies as soon as the asset (or its parent) is offline.
        if not public_visible(conn, asset):
            raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
        return asset
    if user["role"] == "ADMIN":
        return asset
    if user["role"] != "EMPLOYEE" or not public_visible(conn, asset):
        raise not_found("素材不存在或已下架", "ASSET_NOT_AVAILABLE")
    return asset


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    text = header.strip()
    if not text.lower().startswith("bytes="):
        raise ValueError("invalid range")
    spec = text[6:].strip()
    if not spec or "," in spec or "-" not in spec:
        raise ValueError("invalid range")
    start_text, end_text = spec.split("-", 1)
    if start_text == "":
        suffix = int(end_text)
        if suffix <= 0:
            raise ValueError("invalid range")
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(start_text)
        end = int(end_text) if end_text else size - 1
    if start < 0 or start >= size or end < start:
        raise ValueError("invalid range")
    return start, min(end, size - 1)


@router.get("/files/{ticket}", summary="素材文件代理下载")
def download_file(
    ticket: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
):
    record, user = load_ticket(conn, ticket, "download")
    asset = _visible_for_ticket(conn, record["asset_id"], user, "download")
    path = absolute_path(asset.get("file_path"))
    if path is None or not path.exists():
        raise unavailable("存储文件不存在")
    size = path.stat().st_size
    headers = {
        "Content-Disposition": _content_disposition("attachment", asset["original_filename"]),
        "Content-Length": str(size),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(
        _stream(path, 0, size),
        media_type=asset["mime_type"],
        headers=headers,
    )


@router.get("/previews/{ticket}", summary="图片或视频预览内容")
def preview_content(
    ticket: str,
    request: Request,
    w: int | None = Query(None),
    conn: sqlite3.Connection = Depends(get_db),
):
    record, user = load_ticket(conn, ticket, "preview")
    asset = _visible_for_ticket(conn, record["asset_id"], user, "preview")
    if asset["asset_type"] not in {"IMAGE", "VIDEO"}:
        raise unsupported_preview()
    if w is not None and w not in THUMB_WIDTHS:
        raise bad_request("缩略图尺寸仅支持 120、240、480、720")

    if w is not None:
        data = thumbnail_for(asset, w)
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={
                "Content-Length": str(len(data)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    path = absolute_path(asset.get("file_path"))
    if path is None or not path.exists():
        raise unavailable("存储文件不存在")
    size = path.stat().st_size
    base_headers = {
        "Content-Disposition": _content_disposition("inline", asset["original_filename"]),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    range_header = request.headers.get("range")
    if_range = request.headers.get("if-range")
    if range_header and not if_range:
        try:
            parsed = _parse_range(range_header, size)
        except (ValueError, TypeError):
            return Response(
                status_code=416,
                headers={
                    "Content-Range": f"bytes */{size}",
                    **base_headers,
                },
            )
        if parsed is not None:
            start, end = parsed
            length = end - start + 1
            headers = {
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Content-Length": str(length),
            }
            return StreamingResponse(
                _stream(path, start, length),
                status_code=206,
                media_type=asset["mime_type"],
                headers=headers,
            )
    headers = {**base_headers, "Content-Length": str(size)}
    return StreamingResponse(
        _stream(path, 0, size),
        media_type=asset["mime_type"],
        headers=headers,
    )


@router.head("/previews/{ticket}", summary="获取预览文件响应头")
def preview_head(
    ticket: str,
    w: int | None = Query(None),
    conn: sqlite3.Connection = Depends(get_db),
):
    record, user = load_ticket(conn, ticket, "preview")
    asset = _visible_for_ticket(conn, record["asset_id"], user, "preview")
    if asset["asset_type"] not in {"IMAGE", "VIDEO"}:
        raise unsupported_preview()
    if w is not None and w not in THUMB_WIDTHS:
        raise bad_request("缩略图尺寸仅支持 120、240、480、720")
    if w is not None:
        data = thumbnail_for(asset, w)
        return Response(
            headers={
                "Content-Type": "image/jpeg",
                "Content-Length": str(len(data)),
                "Cache-Control": "no-store",
            }
        )
    path = absolute_path(asset.get("file_path"))
    if path is None or not path.exists():
        raise unavailable("存储文件不存在")
    size = path.stat().st_size
    return Response(
        headers={
            "Content-Type": asset["mime_type"],
            "Content-Length": str(size),
            "Content-Disposition": _content_disposition("inline", asset["original_filename"]),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
    )
