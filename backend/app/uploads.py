"""M2 分片上传：会话 → 分片（可重传、可续传）→ 合并校验 → 入库预检。

- 分片暂存在本地 ``UPLOAD_DIR/<upload_id>/``；合并后的文件放进对象存储的
  ``staging/`` 暂存键，正式入库时再移动到素材的原始文件键。
- 合并时流式计算 SHA-256，与客户端声明值比对，并用文件头确认真实类型。
- 预检（``run_precheck``）目前给出完全重复（同 SHA-256）的素材；相似图与
  违禁词风险在 M4 / M6 接入同一个入口。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import config, similarity
from .db import DbConnection, write_audit
from .errors import ApiError, bad_request, conflict, not_found, too_large
from .media import DOC_MIME, IMAGE_MIME, VIDEO_MIME, archive_mime_from_name
from .storage import get_storage
from .timeutil import fmt, now, now_str

ACTIVE = ("UPLOADING", "MERGED", "FAILED")  # statuses that still own temporary files
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".zip", ".rar", ".7z", ".tar", ".gz")


# ---------------------------------------------------------------- file types


def safe_filename(filename: str) -> str:
    name = Path(filename.replace("\\", "/")).name
    name = "".join(ch for ch in name if ch >= " " and ch not in '<>:"|?*').strip(" .")
    return name[:200]


def file_suffix(filename: str) -> str:
    lower = filename.lower()
    for compound in (".tar.gz",):
        if lower.endswith(compound):
            return compound
    return Path(lower).suffix


def detect_type(filename: str) -> tuple[str, str]:
    """``(asset_type, mime)`` from the file name; the content is checked again after merging."""
    suffix = file_suffix(filename)
    if suffix in IMAGE_MIME:
        return "IMAGE", IMAGE_MIME[suffix]
    if suffix in VIDEO_MIME:
        return "VIDEO", VIDEO_MIME[suffix]
    if suffix in DOC_MIME:
        return "DOCUMENT", DOC_MIME[suffix]
    if suffix in ARCHIVE_SUFFIXES:
        return "ARCHIVE", archive_mime_from_name(filename)
    allowed = "、".join(sorted({*IMAGE_MIME, *VIDEO_MIME, *DOC_MIME, ".zip", ".rar", ".7z", ".tar", ".gz"}))
    raise bad_request(f"不支持的文件类型，仅支持：{allowed}", "UNSUPPORTED_FILE_TYPE")


def signature_ok(path: Path, mime: str) -> bool:
    """Magic-number check so a renamed file cannot pass as an image, video or document."""
    with path.open("rb") as handle:
        head = handle.read(64)
        handle.seek(257)
        tar_magic = handle.read(8)
    if mime.startswith("text/"):  # 纯文本族没有可靠的魔数，交由扩展名与提取环节把关
        return True
    checks = {
        "image/jpeg": head.startswith(b"\xff\xd8\xff"),
        "image/png": head.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": head.startswith(b"GIF8"),
        "image/webp": head.startswith(b"RIFF") and head[8:12] == b"WEBP",
        "video/mp4": b"ftyp" in head[4:32],
        "video/quicktime": b"ftyp" in head[4:32] or b"moov" in head[4:32] or b"wide" in head[4:32],
        "video/webm": head.startswith(b"\x1a\x45\xdf\xa3"),
        "application/pdf": head.startswith(b"%PDF"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": head.startswith(b"PK\x03\x04"),
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": head.startswith(b"PK\x03\x04"),
        "application/zip": head.startswith((b"PK\x03\x04", b"PK\x05\x06")),
        "application/vnd.rar": head.startswith(b"Rar!\x1a\x07"),
        "application/x-7z-compressed": head.startswith(b"7z\xbc\xaf\x27\x1c"),
        "application/gzip": head.startswith(b"\x1f\x8b"),
        "application/x-tar": tar_magic.startswith(b"ustar"),
    }
    return checks.get(mime, False)


# ---------------------------------------------------------------- helpers


def _chunk_dir(upload_id: str) -> Path:
    return config.UPLOAD_DIR / upload_id


def _chunk_path(upload_id: str, index: int) -> Path:
    return _chunk_dir(upload_id) / f"{index:05d}.part"


def _expected_chunk_size(session: dict, index: int) -> int:
    chunk = int(session["chunk_size"])
    if index < int(session["total_chunks"]) - 1:
        return chunk
    return int(session["declared_size"]) - chunk * (int(session["total_chunks"]) - 1)


def _discard_temp(session: dict, *, keep_staged: bool = False) -> None:
    shutil.rmtree(_chunk_dir(session["upload_id"]), ignore_errors=True)
    if not keep_staged and session.get("temp_key"):
        get_storage().delete(session["temp_key"])


def _fail(conn: DbConnection, session: dict, error: ApiError) -> ApiError:
    """Persist FAILED even though the request ends in an error (the request transaction rolls back)."""
    conn.execute("DELETE FROM upload_chunks WHERE upload_id = ?", (session["upload_id"],))
    conn.execute(
        "UPDATE upload_sessions SET status = 'FAILED', error_code = ?, updated_at = ? WHERE upload_id = ?",
        (error.code, now_str(), session["upload_id"]),
    )
    conn.commit()
    _discard_temp(session)
    return error


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def session_payload(conn: DbConnection, session: dict) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "uploadId": session["upload_id"],
        "filename": session["filename"],
        "fileSize": int(session["declared_size"]),
        "assetType": session["asset_type"],
        "mimeType": session["mime_type"],
        "chunkSize": int(session["chunk_size"]),
        "totalChunks": int(session["total_chunks"]),
        "status": session["status"],
        "sha256": session.get("sha256"),
        "assetId": session.get("asset_id"),
        "errorCode": session.get("error_code"),
        "createdAt": _text(session["created_at"]),
        "expiresAt": _text(session["expires_at"]),
        "precheck": json.loads(session["precheck_json"]) if session.get("precheck_json") else None,
    }
    if session["status"] == "UPLOADING":
        rows = conn.all(
            "SELECT chunk_index FROM upload_chunks WHERE upload_id = ? ORDER BY chunk_index",
            (session["upload_id"],),
        )
        received = [int(row["chunk_index"]) for row in rows]
        payload["receivedChunks"] = received
        payload["missingChunks"] = sorted(set(range(int(session["total_chunks"]))) - set(received))
    return payload


def load_session(conn: DbConnection, user: dict, upload_id: str) -> dict:
    """An upload session belongs to the administrator who opened it."""
    session = conn.one(
        "SELECT * FROM upload_sessions WHERE upload_id = ? AND user_id = ?",
        (upload_id, user["user_id"]),
    )
    if session is None:
        raise not_found("上传会话不存在", "UPLOAD_NOT_FOUND")
    if session["status"] in ACTIVE and str(session["expires_at"]) <= now_str():
        _expire(conn, session)
        conn.commit()
        raise ApiError(410, "UPLOAD_EXPIRED", "上传会话已过期，请重新上传")
    return session


def _expire(conn: DbConnection, session: dict) -> None:
    conn.execute("DELETE FROM upload_chunks WHERE upload_id = ?", (session["upload_id"],))
    conn.execute(
        "UPDATE upload_sessions SET status = 'EXPIRED', updated_at = ? WHERE upload_id = ?",
        (now_str(), session["upload_id"]),
    )
    conn.execute(
        "UPDATE precheck_records SET decision = 'EXPIRED', decided_at = ? WHERE upload_id = ? AND decision = 'PENDING'",
        (now_str(), session["upload_id"]),
    )
    _discard_temp(session)


def purge_expired(conn: DbConnection) -> int:
    rows = conn.all(
        f"SELECT * FROM upload_sessions WHERE status IN ({', '.join('?' for _ in ACTIVE)}) AND expires_at <= ?",
        (*ACTIVE, now_str()),
    )
    for session in rows:
        _expire(conn, session)
    return len(rows)


# ---------------------------------------------------------------- operations


def create_session(
    conn: DbConnection,
    user: dict,
    *,
    filename: str,
    file_size: int,
    sha256: str | None,
    chunk_size: int | None,
) -> dict:
    purge_expired(conn)
    name = safe_filename(filename)
    if not name:
        raise bad_request("文件名不合法", "INVALID_FILENAME")
    asset_type, mime = detect_type(name)
    if file_size > config.MAX_UPLOAD_BYTES:
        raise too_large(f"文件超过 {config.MAX_UPLOAD_BYTES // 1024**2} MB 上限")
    if asset_type == "ARCHIVE" and file_size > config.MAX_ARCHIVE_BYTES:
        raise too_large(f"压缩包超过 {config.MAX_ARCHIVE_BYTES // 1024**2} MB 上限")
    size = min(max(chunk_size or config.CHUNK_SIZE, config.MIN_CHUNK_SIZE), config.MAX_CHUNK_SIZE)
    upload_id = secrets.token_hex(16)
    stamp = now_str()
    conn.execute(
        """
        INSERT INTO upload_sessions (
            upload_id, user_id, filename, declared_size, declared_sha256, mime_type, asset_type,
            chunk_size, total_chunks, status, temp_key, created_at, updated_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'UPLOADING', ?, ?, ?, ?)
        """,
        (
            upload_id, user["user_id"], name, file_size, sha256.lower() if sha256 else None, mime, asset_type,
            size, math.ceil(file_size / size), f"staging/{upload_id}{file_suffix(name)}",
            stamp, stamp, fmt(now() + timedelta(hours=config.UPLOAD_TTL_HOURS)),
        ),
    )
    session = conn.one("SELECT * FROM upload_sessions WHERE upload_id = ?", (upload_id,))
    payload = session_payload(conn, session)
    if sha256:  # hint only: the authoritative check runs on the merged bytes
        payload["existingAssets"] = exact_duplicates(conn, sha256.lower())
    return payload


def store_chunk(conn: DbConnection, user: dict, upload_id: str, index: int, data: bytes, md5: str | None) -> dict:
    session = load_session(conn, user, upload_id)
    if session["status"] != "UPLOADING":
        raise conflict("该上传已结束，不能再接收分片", "UPLOAD_CLOSED")
    if not 0 <= index < int(session["total_chunks"]):
        raise bad_request("分片序号超出范围", "CHUNK_OUT_OF_RANGE")
    expected = _expected_chunk_size(session, index)
    if len(data) != expected:
        raise bad_request(f"分片大小应为 {expected} 字节，实际 {len(data)} 字节", "CHUNK_SIZE_MISMATCH")
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    if md5 and md5.strip().lower() != digest:
        raise bad_request("分片校验失败，请重传该分片", "CHUNK_CORRUPTED")

    target = _chunk_path(upload_id, index)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(tmp, target)  # a resent chunk simply replaces the old one
    conn.execute(
        "INSERT OR REPLACE INTO upload_chunks (upload_id, chunk_index, size, md5, received_at) VALUES (?, ?, ?, ?, ?)",
        (upload_id, index, len(data), digest, now_str()),
    )
    conn.execute("UPDATE upload_sessions SET updated_at = ? WHERE upload_id = ?", (now_str(), upload_id))
    received = conn.scalar("SELECT COUNT(*) FROM upload_chunks WHERE upload_id = ?", (upload_id,))
    return {"index": index, "size": len(data), "md5": digest, "received": int(received), "total": int(session["total_chunks"])}


def complete(conn: DbConnection, user: dict, upload_id: str) -> dict:
    session = load_session(conn, user, upload_id)
    if session["status"] in {"MERGED", "COMMITTED"}:
        return session_payload(conn, session)  # idempotent
    if session["status"] != "UPLOADING":
        raise conflict("该上传已结束，请重新上传", "UPLOAD_CLOSED")

    total = int(session["total_chunks"])
    rows = conn.all("SELECT chunk_index, size FROM upload_chunks WHERE upload_id = ?", (upload_id,))
    have = {int(row["chunk_index"]) for row in rows if _chunk_path(upload_id, int(row["chunk_index"])).is_file()}
    missing = sorted(set(range(total)) - have)
    if missing:
        shown = "、".join(str(i) for i in missing[:20]) + (" 等" if len(missing) > 20 else "")
        raise conflict(f"还有 {len(missing)} 个分片未上传：{shown}", "CHUNKS_MISSING")

    digest = hashlib.sha256()
    fd, merged_name = tempfile.mkstemp(dir=config.TMP_DIR, suffix=file_suffix(session["filename"]))
    merged = Path(merged_name)
    try:
        with os.fdopen(fd, "wb") as out:
            for index in range(total):
                with _chunk_path(upload_id, index).open("rb") as part:
                    for block in iter(lambda: part.read(1024 * 1024), b""):
                        digest.update(block)
                        out.write(block)
        size = merged.stat().st_size
        sha = digest.hexdigest()
        if size != int(session["declared_size"]):
            raise _fail(conn, session, bad_request("合并后的文件大小与声明不一致", "SIZE_MISMATCH"))
        if session.get("declared_sha256") and session["declared_sha256"] != sha:
            raise _fail(conn, session, bad_request("文件校验值不一致，传输过程中可能损坏，请重新上传", "CHECKSUM_MISMATCH"))
        if not signature_ok(merged, session["mime_type"]):
            raise _fail(conn, session, bad_request("文件内容与扩展名不符", "FILE_TYPE_MISMATCH"))
        precheck = run_precheck(conn, user, session, sha=sha, path=merged)
        get_storage().put_file(session["temp_key"], merged, content_type=session["mime_type"], move=True)
    finally:
        merged.unlink(missing_ok=True)

    _discard_temp(session, keep_staged=True)
    conn.execute("DELETE FROM upload_chunks WHERE upload_id = ?", (upload_id,))
    conn.execute(
        """
        UPDATE upload_sessions SET status = 'MERGED', sha256 = ?, size = ?, precheck_json = ?, error_code = NULL, updated_at = ?
        WHERE upload_id = ?
        """,
        (sha, size, json.dumps(precheck, ensure_ascii=False), now_str(), upload_id),
    )
    write_audit(
        conn,
        action="UPLOAD_COMPLETE",
        operator=user,
        target_type="UPLOAD",
        target_id=upload_id,
        target_name=session["filename"],
        detail={"size": size, "sha256": sha, "exactDuplicates": len(precheck["exactDuplicates"])},
    )
    return session_payload(conn, conn.one("SELECT * FROM upload_sessions WHERE upload_id = ?", (upload_id,)))


def cancel(conn: DbConnection, user: dict, upload_id: str) -> None:
    session = load_session(conn, user, upload_id)
    if session["status"] == "COMMITTED":
        raise conflict("文件已入库，不能取消上传", "UPLOAD_COMMITTED")
    if session["status"] in ACTIVE:
        conn.execute("DELETE FROM upload_chunks WHERE upload_id = ?", (upload_id,))
        conn.execute(
            "UPDATE upload_sessions SET status = 'CANCELLED', updated_at = ? WHERE upload_id = ?",
            (now_str(), upload_id),
        )
        conn.execute("UPDATE precheck_records SET decision = 'CANCELLED', decided_at = ? WHERE upload_id = ? AND decision = 'PENDING'", (now_str(), upload_id))
        _discard_temp(session)


# ---------------------------------------------------------------- precheck (M4 / M6 hook)


def exact_duplicates(conn: DbConnection, sha: str) -> list[dict[str, Any]]:
    rows = conn.all(
        "SELECT asset_id, name, status FROM assets WHERE sha256 = ? AND deleted_at IS NULL ORDER BY created_at LIMIT 10",
        (sha,),
    )
    return [{"assetId": r["asset_id"], "name": r["name"], "status": r["status"]} for r in rows]


def run_precheck(conn: DbConnection, user: dict, session: dict, *, sha: str, path: Path) -> dict[str, Any]:
    """Pre-ingest check on the merged file. Never blocks on its own: the administrator decides.

    ``path`` is the merged local file. Exact duplicates (same SHA-256) and, for images,
    perceptually similar assets (pHash + dHash, multi-index hashing) are reported here;
    M6 adds forbidden-term findings for the file name.
    """
    exact = exact_duplicates(conn, sha)
    exact_ids = {item["assetId"] for item in exact}
    similar: list[dict[str, Any]] = []
    if session["asset_type"] == "IMAGE":
        similar = [item for item in similarity.precheck_similar(conn, path) if item["assetId"] not in exact_ids]
    result: dict[str, Any] = {
        "exactDuplicates": exact,
        "similarDuplicates": similar,
        "riskScore": 0,
        "riskLevel": "LOW",
        "riskHits": [],
        "blocked": False,
    }
    conn.execute(
        """
        INSERT INTO precheck_records (
            upload_id, user_id, filename, exact_duplicates, similar_duplicates, risk_score, risk_level, blocked, decision, created_at
        ) VALUES (?, ?, ?, ?, ?, 0, 'LOW', 0, 'PENDING', ?)
        """,
        (session["upload_id"], user["user_id"], session["filename"], len(exact), len(similar), now_str()),
    )
    return result
