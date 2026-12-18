"""M4 重复 / 相似素材组：建组、推荐保留项、人工确认（合并 / 不是重复 / 忽略）。

分组规则
- 完全相同：SHA-256 一致；相似：pHash 与 dHash 的汉明距离同时低于阈值（见 ``similarity``）。
- 新素材入库后由后台任务调用 ``register``：把它与所有命中的素材并入同一个待处理组；
  命中的素材分属多个待处理组时，这些组合并成一个。
- 人工处理过的成对关系不再提示：“不是重复”写入白名单；“合并”“忽略”之后同一对素材不会再次建组；
  已被合并下架的素材（非保留项）不会再被新素材命中。
- 推荐保留项：分辨率高 → 文件大 → 入库早。

合并：保留项继承其余素材的标签与任务引用，其余素材下架。
"""

from __future__ import annotations

import logging
from datetime import datetime
from itertools import combinations
from typing import Any

from . import fingerprint, similarity
from .assets import MAX_TAGS, load_tags, replace_tags, transition
from .db import DbConnection, paginate, placeholders, write_audit
from .errors import bad_request, conflict, not_found
from .storage import get_storage
from .timeutil import fmt, now_str

logger = logging.getLogger("assethub.duplicates")

GROUP_STATUSES = ("PENDING", "MERGED", "DISMISSED", "IGNORED")
GROUP_KINDS = ("EXACT", "SIMILAR")
MAX_GROUP_MATCHES = 100

# 在库（未删除）成员不足 2 个的待处理组没有意义：不展示，也不计入待处理数。
_LIVE_GROUP = (
    "(SELECT COUNT(*) FROM duplicate_members m JOIN assets a ON a.asset_id = m.asset_id "
    "WHERE m.group_id = g.id AND a.deleted_at IS NULL) >= 2"
)


def _ts(value: Any) -> str | None:
    if value is None:
        return None
    return fmt(value) if isinstance(value, datetime) else str(value)


def pending_count(conn: DbConnection) -> int:
    """待处理组数，和列表同一口径（成员被删到不足 2 个的组不算）。"""
    sql = f"SELECT COUNT(*) AS n FROM duplicate_groups g WHERE g.status = 'PENDING' AND {_LIVE_GROUP}"
    return int(conn.scalar(sql) or 0)


# ---------------------------------------------------------------- fingerprint + grouping


def fingerprint_asset(conn: DbConnection, asset: dict) -> fingerprint.Fingerprint | None:
    """取图片素材的指纹并存库；非图片或无法解码返回 ``None``。"""
    if asset["asset_type"] != "IMAGE":
        return None
    with get_storage().local_copy(asset["storage_key"]) as path:
        fp = fingerprint.compute(path)
    if fp is not None:
        similarity.save_fingerprint(conn, asset["asset_id"], fp)
    return fp


def _decided_together(conn: DbConnection, asset_id: str, others: list[str]) -> set[str]:
    """和 ``asset_id`` 已在某个处理过的组里一起出现的素材（合并 / 不是重复 / 忽略）。"""
    if not others:
        return set()
    rows = conn.all(
        f"""
        SELECT DISTINCT m2.asset_id
        FROM duplicate_members m1
        JOIN duplicate_members m2 ON m2.group_id = m1.group_id
        JOIN duplicate_groups g ON g.id = m1.group_id
        WHERE m1.asset_id = ? AND m2.asset_id IN ({placeholders(len(others))}) AND g.status <> 'PENDING'
        """,
        (asset_id, *others),
    )
    return {row["asset_id"] for row in rows}


def _superseded(conn: DbConnection, ids: list[str]) -> set[str]:
    """已在“合并”里被下架的非保留项。"""
    if not ids:
        return set()
    rows = conn.all(
        f"""
        SELECT DISTINCT m.asset_id
        FROM duplicate_members m JOIN duplicate_groups g ON g.id = m.group_id
        WHERE g.status = 'MERGED' AND m.is_keep = 0 AND m.asset_id IN ({placeholders(len(ids))})
        """,
        ids,
    )
    return {row["asset_id"] for row in rows}


def register(conn: DbConnection, asset_id: str) -> int | None:
    """把素材并入重复组；返回所在待处理组的编号，没有命中则返回 ``None``。"""
    row = conn.one("SELECT asset_id, sha256 FROM assets WHERE asset_id = ? AND deleted_at IS NULL", (asset_id,))
    if row is None or asset_id in _superseded(conn, [asset_id]):
        return None  # 已删除，或已在“合并”里被下架：不再参与建组（全量扫描时也一样）

    matches: dict[str, tuple[int, int]] = {}
    for other in conn.all(
        "SELECT asset_id FROM assets WHERE sha256 = ? AND asset_id <> ? AND deleted_at IS NULL",
        (row["sha256"], asset_id),
    ):
        matches[other["asset_id"]] = (0, 0)
    fp = similarity.load_fingerprint(conn, asset_id)
    if fp is not None:
        for item in similarity.find_similar(conn, fp, exclude_asset_id=asset_id, limit=MAX_GROUP_MATCHES):
            matches.setdefault(item["assetId"], (item["phashDistance"], item["dhashDistance"]))

    candidates = list(matches)
    for skip in (
        similarity.whitelisted_with(conn, asset_id, candidates)
        | _decided_together(conn, asset_id, candidates)
        | _superseded(conn, candidates)
    ):
        matches.pop(skip, None)
    if not matches:
        return None

    ids = [asset_id, *matches]
    existing = [
        int(r["id"])
        for r in conn.all(
            f"""
            SELECT DISTINCT g.id FROM duplicate_groups g JOIN duplicate_members m ON m.group_id = g.id
            WHERE g.status = 'PENDING' AND m.asset_id IN ({placeholders(len(ids))}) ORDER BY g.id
            """,
            ids,
        )
    ]
    stamp = now_str()
    created = not existing
    if existing:
        group_id = existing[0]
        for other in existing[1:]:
            conn.execute(
                """
                INSERT OR IGNORE INTO duplicate_members (group_id, asset_id, phash_distance, dhash_distance, is_keep)
                SELECT ?, asset_id, phash_distance, dhash_distance, 0 FROM duplicate_members WHERE group_id = ?
                """,
                (group_id, other),
            )
            conn.execute("DELETE FROM duplicate_members WHERE group_id = ?", (other,))
            conn.execute("DELETE FROM duplicate_groups WHERE id = ?", (other,))
    else:
        group_id = conn.insert(
            "INSERT INTO duplicate_groups (kind, status, keep_asset_id, note, created_at, updated_at) VALUES ('SIMILAR', 'PENDING', NULL, '', ?, ?)",
            (stamp, stamp),
        )
    conn.executemany(
        "INSERT OR IGNORE INTO duplicate_members (group_id, asset_id, phash_distance, dhash_distance, is_keep) VALUES (?, ?, ?, ?, 0)",
        [(group_id, asset_id, 0, 0)] + [(group_id, other, dist[0], dist[1]) for other, dist in matches.items()],
    )
    if not refresh_group(conn, group_id):
        return None
    if created:
        write_audit(
            conn, action="DUPLICATE_DETECTED", operator=None, target_type="DUPLICATE_GROUP", target_id=str(group_id),
            detail={"assetId": asset_id, "matches": {k: list(v) for k, v in matches.items()}},
        )
    return group_id


def _live_members(conn: DbConnection, group_id: int) -> list[dict]:
    return conn.all(
        """
        SELECT m.asset_id, m.phash_distance, m.dhash_distance, m.is_keep,
               a.id AS seq, a.name, a.asset_type, a.status, a.width, a.height, a.file_size, a.sha256,
               a.risk_level, a.created_at, f.phash, f.dhash
        FROM duplicate_members m
        JOIN assets a ON a.asset_id = m.asset_id
        LEFT JOIN asset_fingerprints f ON f.asset_id = m.asset_id
        WHERE m.group_id = ? AND a.deleted_at IS NULL
        """,
        (group_id,),
    )


def _rank(member: dict) -> tuple:
    """推荐保留项排序：分辨率高 → 文件大 → 入库早。"""
    pixels = int(member["width"] or 0) * int(member["height"] or 0)
    return (-pixels, -int(member["file_size"]), _ts(member["created_at"]) or "", int(member["seq"]))


def refresh_group(conn: DbConnection, group_id: int) -> bool:
    """重新计算待处理组的推荐保留项、类型和各成员到保留项的距离；有效成员不足 2 个则撤销该组。"""
    members = _live_members(conn, group_id)
    if len(members) < 2:
        conn.execute("DELETE FROM duplicate_members WHERE group_id = ?", (group_id,))
        conn.execute("DELETE FROM duplicate_groups WHERE id = ?", (group_id,))
        return False
    keep = min(members, key=_rank)
    kind = "EXACT" if len({m["sha256"] for m in members}) == 1 else "SIMILAR"
    keep_fp = (fingerprint.parse_hex(keep["phash"]), fingerprint.parse_hex(keep["dhash"])) if keep["phash"] else None
    for member in members:
        phash_distance = dhash_distance = 0
        if keep_fp is not None and member["phash"] and member is not keep:
            phash_distance = fingerprint.hamming(keep_fp[0], fingerprint.parse_hex(member["phash"]))
            dhash_distance = fingerprint.hamming(keep_fp[1], fingerprint.parse_hex(member["dhash"]))
        conn.execute(
            "UPDATE duplicate_members SET phash_distance = ?, dhash_distance = ?, is_keep = ? WHERE group_id = ? AND asset_id = ?",
            (phash_distance, dhash_distance, 1 if member is keep else 0, group_id, member["asset_id"]),
        )
    conn.execute(
        "UPDATE duplicate_groups SET kind = ?, keep_asset_id = ?, updated_at = ? WHERE id = ?",
        (kind, keep["asset_id"], now_str(), group_id),
    )
    return True


def step_fingerprint(conn: DbConnection, asset: dict) -> None:
    """入库后台任务的一步：取指纹并建组。"""
    fingerprint_asset(conn, asset)
    register(conn, asset["asset_id"])


# ---------------------------------------------------------------- payloads


def _effective_keep(group: dict, members: list[dict]) -> str | None:
    """待处理组的保留项。库里记的那个素材被删除后，退回到当前最优的在库成员。"""
    if group["status"] != "PENDING" or not members:
        return group["keep_asset_id"]
    if any(m["asset_id"] == group["keep_asset_id"] for m in members):
        return group["keep_asset_id"]
    return min(members, key=_rank)["asset_id"]


def _member_payload(member: dict, keep: str | None) -> dict[str, Any]:
    return {
        "assetId": member["asset_id"],
        "name": member["name"],
        "assetType": member["asset_type"],
        "status": member["status"],
        "width": member["width"],
        "height": member["height"],
        "fileSize": int(member["file_size"]),
        "riskLevel": member["risk_level"],
        "createdAt": _ts(member["created_at"]),
        "isKeep": member["asset_id"] == keep,
        "phashDistance": int(member["phash_distance"]),
        "dhashDistance": int(member["dhash_distance"]),
    }


def _group_payload(group: dict, members: list[dict]) -> dict[str, Any]:
    keep = _effective_keep(group, members)
    ordered = sorted(members, key=lambda m: (m["asset_id"] != keep, _rank(m)))
    return {
        "groupId": int(group["id"]),
        "kind": group["kind"],
        "status": group["status"],
        "keepAssetId": keep,
        "note": group["note"] or "",
        "reviewedBy": group["reviewed_by"],
        "reviewedAt": _ts(group["reviewed_at"]),
        "createdAt": _ts(group["created_at"]),
        "updatedAt": _ts(group["updated_at"]),
        "memberCount": len(ordered),
        "members": [_member_payload(m, keep) for m in ordered],
    }


def _load_group(conn: DbConnection, group_id: int) -> dict:
    group = conn.one("SELECT * FROM duplicate_groups WHERE id = ?", (group_id,))
    if group is None:
        raise not_found("重复组不存在", "DUPLICATE_GROUP_NOT_FOUND")
    return group


def _pending_group(conn: DbConnection, group_id: int) -> dict:
    group = _load_group(conn, group_id)
    if group["status"] != "PENDING":
        raise conflict("该重复组已处理", "DUPLICATE_GROUP_RESOLVED")
    return group


def get_group(conn: DbConnection, group_id: int) -> dict[str, Any]:
    group = _load_group(conn, group_id)
    return _group_payload(group, _live_members(conn, group_id))


def list_groups(
    conn: DbConnection, *, page: int, page_size: int, status: str | None = "PENDING", kind: str | None = None
) -> dict[str, Any]:
    where = [_LIVE_GROUP]
    params: list[Any] = []
    if status:
        where.append("g.status = ?")
        params.append(status)
    if kind:
        where.append("g.kind = ?")
        params.append(kind)
    result = paginate(
        conn,
        "SELECT g.* FROM duplicate_groups g WHERE " + " AND ".join(where),
        params,
        page=page,
        page_size=page_size,
        order_by="g.updated_at DESC, g.id DESC",
    )
    groups = result["items"]
    by_group: dict[int, list[dict]] = {int(g["id"]): [] for g in groups}
    if groups:
        ids = list(by_group)
        rows = conn.all(
            f"""
            SELECT m.group_id, m.asset_id, m.phash_distance, m.dhash_distance, m.is_keep,
                   a.id AS seq, a.name, a.asset_type, a.status, a.width, a.height, a.file_size, a.risk_level, a.created_at
            FROM duplicate_members m JOIN assets a ON a.asset_id = m.asset_id
            WHERE m.group_id IN ({placeholders(len(ids))}) AND a.deleted_at IS NULL
            """,
            ids,
        )
        for member in rows:
            by_group[int(member["group_id"])].append(member)
    result["items"] = [_group_payload(g, by_group[int(g["id"])]) for g in groups]
    result["pending"] = pending_count(conn)
    return result


# ---------------------------------------------------------------- review actions


def _close(conn: DbConnection, user: dict, group_id: int, status: str, note: str, keep: str | None = None) -> None:
    stamp = now_str()
    conn.execute(
        "UPDATE duplicate_groups SET status = ?, note = ?, keep_asset_id = COALESCE(?, keep_asset_id), reviewed_by = ?, reviewed_at = ?, updated_at = ? WHERE id = ?",
        (status, note[:200], keep, user["user_id"], stamp, stamp, group_id),
    )


def merge(conn: DbConnection, user: dict, group_id: int, keep_asset_id: str | None = None, note: str = "") -> dict[str, Any]:
    """确认重复并合并：保留项继承标签与任务引用，其余素材下架。"""
    group = _pending_group(conn, group_id)
    members = _live_members(conn, group_id)
    if len(members) < 2:
        raise conflict("组内有效素材不足 2 个，无需合并", "DUPLICATE_GROUP_STALE")
    ids = [m["asset_id"] for m in members]
    keep = keep_asset_id or _effective_keep(group, members)
    if keep not in ids:
        raise bad_request("保留项必须是该组内的素材", "INVALID_KEEP")
    others = [asset_id for asset_id in ids if asset_id != keep]

    all_tags = load_tags(conn, ids)
    merged_tags = list(all_tags[keep])
    for other in others:
        merged_tags += [tag for tag in all_tags[other] if tag not in merged_tags]
    inherited = [tag for tag in merged_tags if tag not in all_tags[keep]][: max(0, MAX_TAGS - len(all_tags[keep]))]
    if inherited:
        replace_tags(conn, keep, all_tags[keep] + inherited)

    moved_tasks = 0
    for other in others:
        moved_tasks += int(conn.scalar("SELECT COUNT(*) AS n FROM task_assets WHERE asset_id = ?", (other,)) or 0)
        conn.execute(
            "INSERT OR IGNORE INTO task_assets (task_id, asset_id, sort_order) SELECT task_id, ?, sort_order FROM task_assets WHERE asset_id = ?",
            (keep, other),
        )
        conn.execute("DELETE FROM task_assets WHERE asset_id = ?", (other,))

    offlined = []
    for other in others:
        row = conn.one("SELECT * FROM assets WHERE asset_id = ?", (other,))
        if row is not None and row["status"] != "OFFLINE":
            transition(conn, user, row, "OFFLINE", "ASSET_OFFLINE")
            offlined.append(other)

    conn.execute("UPDATE duplicate_members SET is_keep = CASE WHEN asset_id = ? THEN 1 ELSE 0 END WHERE group_id = ?", (keep, group_id))
    _close(conn, user, group_id, "MERGED", note, keep)
    write_audit(
        conn, action="DUPLICATE_MERGE", operator=user, target_type="DUPLICATE_GROUP", target_id=str(group_id),
        detail={"keep": keep, "others": others, "offlined": offlined, "inheritedTags": inherited, "movedTaskRefs": moved_tasks},
    )
    payload = get_group(conn, group_id)
    payload["result"] = {"keepAssetId": keep, "offlined": offlined, "inheritedTags": inherited, "movedTaskRefs": moved_tasks}
    return payload


def dismiss(conn: DbConnection, user: dict, group_id: int, note: str = "") -> dict[str, Any]:
    """不是重复：组内两两成对记入白名单，之后不再提示。"""
    _pending_group(conn, group_id)
    ids = sorted(m["asset_id"] for m in _live_members(conn, group_id))
    stamp = now_str()
    conn.executemany(
        "INSERT OR IGNORE INTO duplicate_whitelist (asset_a, asset_b, created_by, created_at) VALUES (?, ?, ?, ?)",
        [(a, b, user["user_id"], stamp) for a, b in combinations(ids, 2)],
    )
    _close(conn, user, group_id, "DISMISSED", note)
    write_audit(
        conn, action="DUPLICATE_DISMISS", operator=user, target_type="DUPLICATE_GROUP", target_id=str(group_id),
        detail={"assets": ids},
    )
    return get_group(conn, group_id)


def ignore(conn: DbConnection, user: dict, group_id: int, note: str = "") -> dict[str, Any]:
    """忽略：暂不处理，这一组不再出现在待处理里（不进白名单）。"""
    _pending_group(conn, group_id)
    _close(conn, user, group_id, "IGNORED", note)
    write_audit(conn, action="DUPLICATE_IGNORE", operator=user, target_type="DUPLICATE_GROUP", target_id=str(group_id), detail={})
    return get_group(conn, group_id)


# ---------------------------------------------------------------- full rescan


def scan(conn: DbConnection, user: dict, *, limit: int = 500) -> dict[str, Any]:
    """补算缺失的图片指纹（最多 ``limit`` 张），再对全部素材重新建组。阈值调整后可用它重建。

    纯色或无法解码的图片没有指纹，每次扫描都会重试一次并计入 ``skipped``；它们仍参与 SHA-256 完全重复判断。
    """
    missing = conn.all(
        """
        SELECT a.* FROM assets a LEFT JOIN asset_fingerprints f ON f.asset_id = a.asset_id
        WHERE a.deleted_at IS NULL AND a.asset_type = 'IMAGE' AND f.asset_id IS NULL ORDER BY a.id LIMIT ?
        """,
        (limit,),
    )
    computed = skipped = failed = 0
    for row in missing:
        try:
            if fingerprint_asset(conn, row) is not None:
                computed += 1
            else:
                skipped += 1  # 纯色或无法解码：没有可比对的内容，只参与 SHA-256 完全重复判断
        except Exception:  # 对象缺失或存储暂不可用：记为失败并继续下一张
            logger.exception("fingerprint failed for %s", row["asset_id"])
            failed += 1
    asset_ids = [r["asset_id"] for r in conn.all("SELECT asset_id FROM assets WHERE deleted_at IS NULL ORDER BY id")]
    for asset_id in asset_ids:
        register(conn, asset_id)
    pending = pending_count(conn)
    result = {"scanned": len(asset_ids), "fingerprinted": computed, "skipped": skipped, "failed": failed, "pendingGroups": pending}
    write_audit(conn, action="DUPLICATE_SCAN", operator=user, target_type="DUPLICATE_GROUP", detail=result)
    return result
