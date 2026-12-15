"""Baseline data every installation needs, demo or not: permission points,
the three built-in roles with their default grants, starter categories and
the initial system administrator. Safe to run on every start."""

from __future__ import annotations

from . import config
from .db import DbConnection, new_user_id
from .passwords import hash_password
from .timeutil import now_str

SYS_ADMIN = "SYS_ADMIN"
ASSET_ADMIN = "ASSET_ADMIN"
STAFF = "STAFF"

PERMISSIONS: tuple[tuple[str, str, str], ...] = (
    ("user:manage", "账号与门店管理", "M1"),
    ("role:manage", "角色权限配置", "M1"),
    ("asset:write", "素材入库与编辑", "M2"),
    ("asset:read", "浏览素材", "M3"),
    ("asset:publish", "素材上下架", "M3"),
    ("asset:delete", "删除素材", "M3"),
    ("category:manage", "分类维护", "M3"),
    ("detection:review", "重复与合规复核", "M4"),
    ("term:manage", "违禁词与变体维护", "M6"),
    ("task:manage", "任务与活动包管理", "M7"),
    ("task:claim", "领取任务", "M7"),
    ("asset:download", "下载素材", "M7"),
    ("audit:read", "查看操作日志与下载记录", "M8"),
    ("stats:read", "查看统计看板", "M8"),
    ("assistant:use", "使用 AI 助手", "M9"),
)

ROLES: tuple[tuple[str, str, str], ...] = (
    (SYS_ADMIN, "系统管理员", "账号、角色权限、门店与审计"),
    (ASSET_ADMIN, "素材管理员", "素材入库与管理、检测复核、违禁词与任务"),
    (STAFF, "门店员工", "浏览下载素材、领取任务、使用 AI 助手"),
)

DEFAULT_GRANTS: dict[str, tuple[str, ...]] = {
    SYS_ADMIN: ("user:manage", "role:manage", "audit:read", "stats:read"),
    ASSET_ADMIN: (
        "asset:read", "asset:download", "asset:write", "asset:publish", "asset:delete",
        "category:manage", "detection:review", "term:manage", "task:manage", "stats:read",
    ),
    STAFF: ("asset:read", "asset:download", "task:claim", "assistant:use"),
}

# Grants that can never be removed, otherwise nobody could repair the RBAC setup.
LOCKED_GRANTS: tuple[tuple[str, str], ...] = ((SYS_ADMIN, "user:manage"), (SYS_ADMIN, "role:manage"))

DEFAULT_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("PRODUCT", "商品图"),
    ("POSTER", "宣传海报"),
    ("VIDEO", "短视频"),
    ("PROMO", "活动物料"),
    ("TRAINING", "培训资料"),
    ("BRAND", "品牌规范"),
)


def ensure_baseline(conn: DbConnection) -> None:
    for code, name, module in PERMISSIONS:
        conn.execute("INSERT OR IGNORE INTO permissions (perm_code, name, module) VALUES (?, ?, ?)", (code, name, module))
    for code, name, description in ROLES:
        conn.execute(
            "INSERT OR IGNORE INTO roles (role_code, name, description, builtin) VALUES (?, ?, ?, 1)",
            (code, name, description),
        )
        # Seed default grants only once, so later edits in the UI are kept.
        if not conn.scalar("SELECT COUNT(*) FROM role_permissions WHERE role_code = ?", (code,)):
            conn.executemany(
                "INSERT INTO role_permissions (role_code, perm_code) VALUES (?, ?)",
                [(code, perm) for perm in DEFAULT_GRANTS[code]],
            )
    conn.executemany("INSERT OR IGNORE INTO role_permissions (role_code, perm_code) VALUES (?, ?)", LOCKED_GRANTS)

    if not conn.scalar("SELECT COUNT(*) FROM categories"):
        created = now_str()
        conn.executemany(
            "INSERT INTO categories (code, name, sort_order, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
            [(code, name, index * 10, created) for index, (code, name) in enumerate(DEFAULT_CATEGORIES, 1)],
        )

    if not conn.scalar("SELECT COUNT(*) FROM users WHERE role_code = ?", (SYS_ADMIN,)):
        conn.execute(
            """
            INSERT INTO users (
                user_id, username, display_name, phone, role_code, store_code, status,
                password_hash, password_version, must_change_password, failed_attempts, created_at
            ) VALUES (?, ?, '系统管理员', NULL, ?, NULL, 'ACTIVE', ?, 1, 1, 0, ?)
            """,
            (new_user_id(conn), config.ADMIN_USERNAME, SYS_ADMIN, hash_password(config.ADMIN_PASSWORD), now_str()),
        )
