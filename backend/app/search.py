"""M5 内容索引与检索：切片入库、倒排索引、BM25 关键词检索、内容/图片相似检索。

索引在入库后台任务里执行（``jobs.STEPS`` 的 ``index`` 步骤），素材编辑后由路由重新登记任务。
打分：查询词条命中切片按 ``tf × idf × 字段权重`` 累加到素材；标题/标签命中权重高于正文。
"""

from __future__ import annotations

import logging
import math
import tempfile
from pathlib import Path
from typing import Any

from . import assets, config, extract, fingerprint, library, similarity, textindex
from .auth import has_permission
from .db import DbConnection, placeholders
from .errors import bad_request
from .storage import get_storage
from .uploads import file_suffix

logger = logging.getLogger("assethub.search")

FIELD_WEIGHTS = {"TITLE": 3.0, "TAGS": 2.5, "FILENAME": 1.5, "DESCRIPTION": 1.2, "CONTENT": 1.0, "OCR": 1.0}
MAX_SNIPPETS = 2
MAX_IMAGE_QUERY_BYTES = 32 * 1024 * 1024
MAX_RADIUS = 24


# ---------------------------------------------------------------- indexing


def _field_texts(conn: DbConnection, asset: dict) -> tuple[dict[str, str], list[str]]:
    """该素材可索引的各字段文本；提取失败记入 errors 并降级为只索引元数据。"""
    asset_id = asset["asset_id"]
    texts: dict[str, str] = {
        "TITLE": asset["name"],
        "DESCRIPTION": asset["description"] or "",
        "FILENAME": asset["original_filename"] or "",
        "TAGS": " ".join(assets.load_tags(conn, [asset_id])[asset_id]),
    }
    errors: list[str] = []
    suffix = file_suffix(asset["original_filename"] or "")
    try:
        with get_storage().local_copy(asset["storage_key"]) as path:
            if asset["asset_type"] == "DOCUMENT":
                content = extract.extract_document(path, suffix)
                if content:
                    texts["CONTENT"] = content
            elif asset["asset_type"] == "IMAGE":
                ocr = extract.ocr_image(path)
                if ocr:
                    texts["OCR"] = ocr
    except extract.ExtractError as exc:
        errors.append(str(exc))
    return {field: text for field, text in texts.items() if text.strip()}, errors


def index_asset(conn: DbConnection, asset: dict) -> dict[str, Any]:
    """重建该素材的切片与倒排索引（先删后建，可重复执行）。"""
    asset_id = asset["asset_id"]
    conn.execute(
        f"DELETE FROM index_terms WHERE chunk_id IN (SELECT id FROM asset_chunks WHERE asset_id = {placeholders(1)})",
        (asset_id,),
    )
    conn.execute("DELETE FROM asset_chunks WHERE asset_id = ?", (asset_id,))
    texts, errors = _field_texts(conn, asset)
    chunks = terms = 0
    for field, text in texts.items():
        for chunk in textindex.split_chunks(text):
            chunk_id = conn.insert(
                "INSERT INTO asset_chunks (asset_id, seq, field, content, start_offset, end_offset, token_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (asset_id, chunk.seq, field, chunk.content, chunk.start, chunk.end, len(textindex.tokenize(chunk.content))),
            )
            counts = textindex.term_freq(chunk.content)
            if counts:
                conn.executemany(
                    "INSERT INTO index_terms (term, chunk_id, tf) VALUES (?, ?, ?)",
                    [(term, chunk_id, tf) for term, tf in counts.items()],
                )
                terms += len(counts)
            chunks += 1
    return {"assetId": asset_id, "fields": sorted(texts), "chunks": chunks, "terms": terms, "errors": errors}


def step_index(conn: DbConnection, asset: dict) -> None:
    """入库后台任务的一步：重建内容索引。提取失败只降级，不算步骤失败。"""
    index_asset(conn, asset)


# ---------------------------------------------------------------- shared query helpers


def _filter_conditions(
    conn: DbConnection, *, category_code: str | None, asset_type: str | None, tag: str | None
) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if category_code:
        where.append("a.category_code = ?")
        params.append(category_code)
    if asset_type:
        if asset_type not in assets.ASSET_TYPES:
            raise bad_request(f"筛选值不合法：{asset_type}", "VALIDATION_ERROR")
        where.append("a.asset_type = ?")
        params.append(asset_type)
    if tag and tag.strip():
        where.append("EXISTS (SELECT 1 FROM asset_tags t WHERE t.asset_id = a.asset_id AND t.tag = ?)")
        params.append(tag.strip())
    return where, params


def _asset_rows(
    conn: DbConnection,
    user: dict,
    ids: list[str],
    *,
    category_code: str | None = None,
    asset_type: str | None = None,
    tag: str | None = None,
) -> dict[str, dict]:
    """候选素材里当前可见的那些；可选按分类/类型/标签过滤。"""
    rows: dict[str, dict] = {}
    for offset in range(0, len(ids), 500):
        batch = ids[offset : offset + 500]
        marks = placeholders(len(batch))
        found = conn.all(f"{assets._SELECT} WHERE a.asset_id IN ({marks})", batch)
        visible = {
            row["asset_id"]: row
            for row in found
            if row["deleted_at"] is None
            and not row["parent_id"]
            and (has_permission(user, "asset:write") or row["status"] == "PUBLISHED")
        }
        rows.update(visible)
    if not rows:
        return rows
    extra_where, extra_params = _filter_conditions(conn, category_code=category_code, asset_type=asset_type, tag=tag)
    if extra_where:
        all_ids = list(rows)
        marks = placeholders(len(all_ids))
        filtered = {
            r["asset_id"]
            for r in conn.all(
                f"SELECT a.asset_id FROM assets a WHERE a.asset_id IN ({marks}) AND " + " AND ".join(extra_where),
                (*all_ids, *extra_params),
            )
        }
        rows = {aid: rows[aid] for aid in filtered}
    return rows


def _page(items: list[dict[str, Any]], page: int, page_size: int) -> dict[str, Any]:
    start = (page - 1) * page_size
    return {"items": items[start : start + page_size], "total": len(items), "page": page, "pageSize": page_size}


# ---------------------------------------------------------------- keyword search (BM25-ish)


def keyword_search(
    conn: DbConnection,
    user: dict,
    *,
    query: str,
    page: int,
    page_size: int,
    category_code: str | None = None,
    asset_type: str | None = None,
    tag: str | None = None,
) -> dict[str, Any]:
    terms = textindex.query_terms(query)
    result: dict[str, Any] = {"terms": terms, **_page([], page, page_size)}
    if not terms:
        return result

    total_chunks = int(conn.scalar("SELECT COUNT(*) FROM asset_chunks") or 0)
    chunk_tf: dict[int, float] = {}
    for term in terms:
        rows = conn.all("SELECT chunk_id, tf FROM index_terms WHERE term = ?", (term,))
        if not rows:
            continue
        idf = math.log(1 + total_chunks / (1 + len(rows)))
        for row in rows:
            chunk_tf[int(row["chunk_id"])] = chunk_tf.get(int(row["chunk_id"]), 0.0) + idf * float(row["tf"])

    chunk_rows = {}
    for start in range(0, len(chunk_tf), 500):
        batch = list(chunk_tf)[start : start + 500]
        marks = placeholders(len(batch))
        for row in conn.all(
            f"SELECT id, asset_id, field, content FROM asset_chunks WHERE id IN ({marks})", batch
        ):
            chunk_rows[int(row["id"])] = row
    scores: dict[str, float] = {}
    best: dict[str, list[tuple[float, dict]]] = {}
    for chunk_id, weight in chunk_tf.items():
        row = chunk_rows.get(chunk_id)
        if row is None:
            continue
        asset_id = row["asset_id"]
        score = weight * FIELD_WEIGHTS.get(row["field"], 1.0)
        scores[asset_id] = scores.get(asset_id, 0.0) + score
        bucket = best.setdefault(asset_id, [])
        bucket.append((score, {"field": row["field"], "content": row["content"]}))
    for asset_id, bucket in best.items():
        bucket.sort(key=lambda item: -item[0])

    rows = _asset_rows(
        conn, user, list(scores), category_code=category_code, asset_type=asset_type, tag=tag
    )

    ranked = sorted(
        ((score, asset_id) for asset_id, score in scores.items() if asset_id in rows),
        key=lambda item: (-item[0], item[1]),
    )
    page_items = ranked[(page - 1) * page_size : page * page_size]
    tags = assets.load_tags(conn, [asset_id for _, asset_id in page_items])
    items = []
    for score, asset_id in page_items:
        row = rows[asset_id]
        snippets = [
            {"field": hit["field"], "snippet": textindex.snippet(hit["content"], terms)}
            for _, hit in (best.get(asset_id) or [])[:MAX_SNIPPETS]
        ]
        items.append(
            {
                "assetId": asset_id,
                "name": row["name"],
                "assetType": row["asset_type"],
                "categoryCode": row["category_code"],
                "categoryName": row["category_name"],
                "tags": tags.get(asset_id, []),
                "score": round(score, 4),
                "snippets": snippets,
            }
        )
    result.update({"items": items, "total": len(ranked), "page": page, "pageSize": page_size})
    return result


# ---------------------------------------------------------------- content-similar search


def similar_content(conn: DbConnection, user: dict, asset_id: str, *, page: int, page_size: int) -> dict[str, Any]:
    """按正文切片的词条向量余弦相似度找相似文本素材。"""
    base = library.visible_asset(conn, user, asset_id)
    rows = conn.all(
        """
        SELECT ac.asset_id AS asset_id, it.term AS term, SUM(it.tf) AS weight
        FROM index_terms it JOIN asset_chunks ac ON ac.id = it.chunk_id
        WHERE ac.field IN ('CONTENT', 'OCR')
        GROUP BY ac.asset_id, it.term
        """
    )
    vectors: dict[str, dict[str, float]] = {}
    for row in rows:
        vectors.setdefault(row["asset_id"], {})[row["term"]] = float(row["weight"])
    base_vec = vectors.pop(asset_id, {})
    base_norm = math.sqrt(sum(weight * weight for weight in base_vec.values())) or 1.0
    rows_by_id = _asset_rows(conn, user, list(vectors))
    scored: list[tuple[float, str]] = []
    for other_id, vec in vectors.items():
        if other_id not in rows_by_id or not vec:
            continue
        norm = math.sqrt(sum(weight * weight for weight in vec.values())) or 1.0
        small, large = (base_vec, vec) if len(base_vec) <= len(vec) else (vec, base_vec)
        dot = sum(weight * large.get(term, 0.0) for term, weight in small.items())
        score = dot / (base_norm * norm)
        if score > 0:
            scored.append((score, other_id))
    scored.sort(key=lambda item: (-item[0], item[1]))
    items = [
        {"assetId": asset_id_, "name": rows_by_id[asset_id_]["name"], "assetType": rows_by_id[asset_id_]["asset_type"], "score": round(score, 4)}
        for score, asset_id_ in scored
    ]
    return {"assetId": asset_id, "baseName": base["name"], **_page(items, page, page_size)}


# ---------------------------------------------------------------- image search


def image_search(
    conn: DbConnection,
    user: dict,
    *,
    asset_id: str | None = None,
    image_bytes: bytes | None = None,
    p_radius: int | None = None,
    d_radius: int | None = None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    """以图搜图：给定素材或上传的图片字节，按 pHash/dHash 距离排序。"""
    if asset_id:
        library.visible_asset(conn, user, asset_id)  # 权限与可见性校验
        fp = similarity.load_fingerprint(conn, asset_id)
        if fp is None:
            raise bad_request("该素材没有可用的图片指纹", "NO_FINGERPRINT")
    elif image_bytes:
        if len(image_bytes) > MAX_IMAGE_QUERY_BYTES:
            raise bad_request("检索图片过大", "FILE_TOO_LARGE")
        fd, name = tempfile.mkstemp(dir=config.TMP_DIR, suffix=".png")
        path = Path(name)
        try:
            import os

            with os.fdopen(fd, "wb") as handle:
                handle.write(image_bytes)
            fp = fingerprint.compute(path)
        finally:
            path.unlink(missing_ok=True)
        if fp is None:
            raise bad_request("图片无法解码或没有可辨认内容", "IMAGE_UNREADABLE")
    else:
        raise bad_request("缺少素材编号或图片内容", "VALIDATION_ERROR")

    p_max = min(p_radius or config.PHASH_THRESHOLD, MAX_RADIUS)
    d_max = min(d_radius or config.DHASH_THRESHOLD, MAX_RADIUS)
    found = similarity.find_similar(
        conn, fp, exclude_asset_id=asset_id, p_max=p_max, d_max=d_max,
        published_only=not has_permission(user, "asset:write"),
    )
    rows_by_id = _asset_rows(conn, user, [item["assetId"] for item in found])
    items = [
        {
            "assetId": item["assetId"],
            "name": rows_by_id[item["assetId"]]["name"],
            "assetType": rows_by_id[item["assetId"]]["asset_type"],
            "phashDistance": item["phashDistance"],
            "dhashDistance": item["dhashDistance"],
        }
        for item in found
        if item["assetId"] in rows_by_id
    ]
    return {"thresholds": {"phash": p_max, "dhash": d_max}, **_page(items, page, page_size)}
