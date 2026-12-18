"""素材入库后的后台任务：指纹与重复检测 → 内容索引 → 合规检测。

每一步使用独立连接和事务：某一步失败只回滚这一步，不影响其他步骤；全部成功则
``assets.index_status`` 为 ``DONE``，否则为 ``FAILED``，具体步骤结果写进审计。
调用方必须先提交请求事务，再登记本任务（任务里读不到未提交的素材）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from . import compliance, duplicates, search
from .db import DbConnection, get_conn, write_audit

logger = logging.getLogger("assethub.jobs")

Step = Callable[[DbConnection, dict], None]

# 顺序执行：指纹与重复组 → 内容索引 → 合规检测。
STEPS: list[tuple[str, Step]] = [
    ("fingerprint", duplicates.step_fingerprint),
    ("index", search.step_index),
    ("compliance", compliance.step_compliance),
]


def _set_status(asset_id: str, status: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE assets SET index_status = ? WHERE asset_id = ?", (status, asset_id))


def run_asset_jobs(asset_id: str) -> dict[str, str]:
    """依次执行各步骤，返回 ``{步骤: OK | 异常类型}``；素材已删除则直接返回空结果。"""
    with get_conn() as conn:
        asset = conn.one("SELECT asset_id FROM assets WHERE asset_id = ? AND deleted_at IS NULL", (asset_id,))
    if asset is None:
        return {}
    _set_status(asset_id, "RUNNING")

    results: dict[str, str] = {}
    for name, step in STEPS:
        try:
            with get_conn() as conn:
                row = conn.one("SELECT * FROM assets WHERE asset_id = ? AND deleted_at IS NULL", (asset_id,))
                if row is None:
                    break
                step(conn, row)
            results[name] = "OK"
        except Exception as exc:  # 单步失败不拖垮其他步骤
            logger.exception("asset job %s failed for %s", name, asset_id)
            results[name] = type(exc).__name__

    ok = all(value == "OK" for value in results.values())
    with get_conn() as conn:
        conn.execute("UPDATE assets SET index_status = ? WHERE asset_id = ?", ("DONE" if ok else "FAILED", asset_id))
        write_audit(
            conn, action="ASSET_INDEX", operator=None, target_type="ASSET", target_id=asset_id,
            detail={"steps": results}, result="SUCCESS" if ok else "FAILURE", error_code=None if ok else "INDEX_STEP_FAILED",
        )
    return results
