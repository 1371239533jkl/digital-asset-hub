"""M4 指纹存取与相似图检索（多索引哈希）。

只依赖数据层与指纹算法，入库预检（``uploads``）和重复组（``duplicates``）都从这里取数，
避免素材模块与上传模块互相引用。

检索流程：把查询图的 pHash 拆成 4 段，每段枚举汉明半径 ``阈值 // 4`` 内的取值
（阈值 10 时每段 137 个），用 ``p0..p3`` 四列的索引召回候选；再对候选精确计算
pHash / dHash 的全长汉明距离，两者同时不超过各自阈值才算相似。
鸽巢原理保证召回阶段不会漏掉距离不超过阈值的素材。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config, fingerprint
from .db import DbConnection, placeholders
from .fingerprint import Fingerprint
from .timeutil import now_str

# 阈值被调得很大时，候选值的 IN 列表会变得很长：超过这个总数就改为全表精确比较。
MIH_MAX_VALUES = 6000


def save_fingerprint(conn: DbConnection, asset_id: str, fp: Fingerprint) -> None:
    p0, p1, p2, p3 = fp.segments
    conn.execute(
        """
        INSERT OR REPLACE INTO asset_fingerprints (asset_id, phash, dhash, p0, p1, p2, p3, computed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (asset_id, fp.phash_hex, fp.dhash_hex, p0, p1, p2, p3, now_str()),
    )


def load_fingerprint(conn: DbConnection, asset_id: str) -> Fingerprint | None:
    row = conn.one("SELECT phash, dhash FROM asset_fingerprints WHERE asset_id = ?", (asset_id,))
    if row is None:
        return None
    return Fingerprint(fingerprint.parse_hex(row["phash"]), fingerprint.parse_hex(row["dhash"]))


def find_similar(
    conn: DbConnection,
    fp: Fingerprint,
    *,
    exclude_asset_id: str | None = None,
    limit: int = 20,
    p_max: int | None = None,
    d_max: int | None = None,
    published_only: bool = False,
) -> list[dict[str, Any]]:
    """库内与 ``fp`` 相似的素材（不含已删除），按距离从近到远。

    ``p_max`` / ``d_max`` 覆盖配置阈值（以图搜图可放宽半径）；``published_only``
    供员工端检索只看已上架素材。
    """
    p_max = config.PHASH_THRESHOLD if p_max is None else p_max
    d_max = config.DHASH_THRESHOLD if d_max is None else d_max
    values = fingerprint.candidate_values(fp.phash, p_max)
    sql = (
        "SELECT f.asset_id, f.phash, f.dhash, a.name, a.status "
        "FROM asset_fingerprints f JOIN assets a ON a.asset_id = f.asset_id "
        "WHERE a.deleted_at IS NULL"
        + (" AND a.status = 'PUBLISHED'" if published_only else "")
    )
    params: list[Any] = []
    if sum(len(v) for v in values) <= MIH_MAX_VALUES:
        sql += " AND (" + " OR ".join(f"f.p{i} IN ({placeholders(len(v))})" for i, v in enumerate(values)) + ")"
        for segment_values in values:
            params.extend(segment_values)
    if exclude_asset_id:
        sql += " AND f.asset_id <> ?"
        params.append(exclude_asset_id)

    found: list[dict[str, Any]] = []
    for row in conn.all(sql, params):
        phash_distance = fingerprint.hamming(fp.phash, fingerprint.parse_hex(row["phash"]))
        dhash_distance = fingerprint.hamming(fp.dhash, fingerprint.parse_hex(row["dhash"]))
        if phash_distance <= p_max and dhash_distance <= d_max:
            found.append(
                {
                    "assetId": row["asset_id"],
                    "name": row["name"],
                    "status": row["status"],
                    "phashDistance": phash_distance,
                    "dhashDistance": dhash_distance,
                }
            )
    found.sort(key=lambda item: (item["phashDistance"] + item["dhashDistance"], item["assetId"]))
    return found[:limit]


def precheck_similar(conn: DbConnection, path: Path) -> list[dict[str, Any]]:
    """入库预检：对合并后的图片文件取指纹，返回库内相似素材；解码失败当作没有。"""
    fp = fingerprint.compute(path)
    if fp is None:
        return []
    return find_similar(conn, fp)


def whitelisted_with(conn: DbConnection, asset_id: str, others: list[str]) -> set[str]:
    """``others`` 里被人工判定为“不是重复”的素材（白名单里 asset_a < asset_b）。"""
    if not others:
        return set()
    marks = placeholders(len(others))
    rows = conn.all(
        f"""
        SELECT asset_a, asset_b FROM duplicate_whitelist
        WHERE (asset_a = ? AND asset_b IN ({marks})) OR (asset_b = ? AND asset_a IN ({marks}))
        """,
        (asset_id, *others, asset_id, *others),
    )
    return {row["asset_b"] if row["asset_a"] == asset_id else row["asset_a"] for row in rows}
