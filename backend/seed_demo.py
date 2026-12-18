"""Demo 种子数据脚本：为本地开发环境写入示范素材、任务、违禁词与员工账号。

用法：
    cd backend
    python seed_demo.py          # 默认 SQLite
    ASSETHUB_DB_DRIVER=mysql python seed_demo.py

说明：
- 脚本幂等（已存在的数据不重复写入）。
- 密码均为 Admin12345（管理员）和 Staff12345（员工）。
- 写入 10 个示范素材（用 1×1 像素 PNG 占位），3 个任务，5 个违禁词。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("ASSETHUB_SECRET_KEY", "dev-secret-key-for-demo-only")

# 启动前确保 DB 已初始化（会自动建表和 baseline 数据）
from app.db import init_db, get_conn  # noqa: E402
from app.passwords import hash_password  # noqa: E402
from app.timeutil import now_str  # noqa: E402

init_db()

# 1×1 透明 PNG（占位文件，不走真实存储）
_TINY_PNG = bytes([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
    0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
    0x08, 0x06, 0x00, 0x00, 0x00, 0x1f, 0x15, 0xc4,
    0x89, 0x00, 0x00, 0x00, 0x0a, 0x49, 0x44, 0x41,
    0x54, 0x78, 0x9c, 0x62, 0x00, 0x00, 0x00, 0x02,
    0x00, 0x01, 0xe5, 0x27, 0xde, 0xfc, 0x00, 0x00,
    0x00, 0x00, 0x49, 0x45, 0x4e, 0x44, 0xae, 0x42,
    0x60, 0x82,
])

# 示范素材定义
ASSETS = [
    ("AS00000000001", "夏日饮料海报", "IMAGE", "POSTER", "image/jpeg", "summer_drink.jpg"),
    ("AS00000000002", "冬季保暖宣传图", "IMAGE", "POSTER", "image/jpeg", "winter_warm.jpg"),
    ("AS00000000003", "门店培训手册", "DOCUMENT", "TRAINING", "application/pdf", "training_manual.pdf"),
    ("AS00000000004", "新品发布短视频", "VIDEO", "PRODUCT", "video/mp4", "new_product.mp4"),
    ("AS00000000005", "品牌规范文档", "DOCUMENT", "BRAND", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "brand_guide.docx"),
    ("AS00000000006", "活动物料压缩包", "ARCHIVE", "PROMO", "application/zip", "event_materials.zip"),
    ("AS00000000007", "商品主图集", "IMAGE", "PRODUCT", "image/jpeg", "product_main.jpg"),
    ("AS00000000008", "节日促销海报", "IMAGE", "POSTER", "image/jpeg", "holiday_poster.jpg"),
    ("AS00000000009", "员工手册 2026", "DOCUMENT", "TRAINING", "text/plain", "employee_handbook.txt"),
    ("AS00000000010", "门店 VI 标准", "IMAGE", "BRAND", "image/png", "vi_standard.png"),
]

# 示范任务
TASKS = [
    ("TK001", "夏日饮品活动素材包", "门店夏季饮品推广物料，含海报与短视频，请按时在社群分发。"),
    ("TK002", "冬季保暖专场活动", "冬季新品上市活动素材，包含宣传图与活动说明，截止本月底。"),
    ("TK003", "节日促销全套物料", "节假日大促素材包，请参照品牌规范文档统一发布。"),
]

# 示范违禁词
FORBIDDEN_TERMS = [
    ("违规内容", "GENERAL", 5),
    ("侵权素材", "LEGAL", 4),
    ("低价仿品", "BUSINESS", 3),
    ("超级便宜", "MARKETING", 2),
    ("绝对第一", "MARKETING", 2),
]

# 示范员工账号
EMPLOYEES = [
    ("EMP00000001", "staff01", "张三", "13800138001", "STORE001"),
    ("EMP00000002", "staff02", "李四", "13800138002", "STORE001"),
    ("EMP00000003", "staff03", "王五", "13800138003", "STORE002"),
]


def run():
    with get_conn() as conn:
        created = now_str()
        # 确保分类存在
        for code, name in [
            ("POSTER", "宣传海报"), ("PRODUCT", "商品图"),
            ("TRAINING", "培训资料"), ("BRAND", "品牌规范"),
            ("PROMO", "活动物料"),
        ]:
            conn.execute(
                "INSERT OR IGNORE INTO categories (code, name, sort_order, enabled, created_at)"
                " VALUES (?, ?, 0, 1, ?)",
                (code, name, created),
            )

        # 写入示范素材
        for asset_id, name, atype, cat, mime, fname in ASSETS:
            existing = conn.one("SELECT asset_id FROM assets WHERE asset_id = ?", (asset_id,))
            if existing:
                continue
            storage_key = f"demo/{asset_id}/{fname}"
            # 把占位文件写到本地存储
            from app import config
            dest = config.DATA_DIR / "storage" / storage_key
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                dest.write_bytes(_TINY_PNG)
            conn.execute(
                """
                INSERT INTO assets (asset_id, name, description, asset_type, category_code,
                    status, storage_key, original_filename, file_size, mime_type, sha256,
                    index_status, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'PUBLISHED', ?, ?, ?, ?, ?, 'DONE',
                    'ADMIN000001', ?, ?)
                """,
                (asset_id, name, f"示范素材：{name}", atype, cat,
                 storage_key, fname, len(_TINY_PNG), mime, "0" * 64, created, created),
            )
            print(f"  素材 {asset_id} {name}")

        # 写入示范任务
        for task_id, title, content in TASKS:
            if conn.one("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)):
                continue
            conn.execute(
                """
                INSERT INTO tasks (task_id, title, content, status, store_scope,
                    published_at, created_by, created_at, updated_at)
                VALUES (?, ?, ?, 'PUBLISHED', 'ALL', ?, 'ADMIN000001', ?, ?)
                """,
                (task_id, title, content, created, created, created),
            )
            # 绑定前两个素材到任务
            for i, (aid, *_) in enumerate(ASSETS[:2]):
                conn.execute(
                    "INSERT OR IGNORE INTO task_assets (task_id, asset_id, sort_order) VALUES (?, ?, ?)",
                    (task_id, aid, i),
                )
            print(f"  任务 {task_id} {title}")

        # 写入违禁词
        for term, category, severity in FORBIDDEN_TERMS:
            if conn.one("SELECT id FROM forbidden_terms WHERE term = ?", (term,)):
                continue
            conn.execute(
                "INSERT INTO forbidden_terms (term, category, severity, enabled, created_by, created_at)"
                " VALUES (?, ?, ?, 1, 'ADMIN000001', ?)",
                (term, category, severity, created),
            )
            print(f"  违禁词 [{severity}] {term}")

        # 写入员工账号
        for uid, username, display_name, phone, store_code in EMPLOYEES:
            if conn.one("SELECT user_id FROM users WHERE user_id = ?", (uid,)):
                continue
            pw = hash_password("Staff12345")
            conn.execute(
                """
                INSERT INTO users (user_id, username, display_name, phone, role_code,
                    store_code, status, password_hash, password_version, must_change_password,
                    failed_attempts, created_at)
                VALUES (?, ?, ?, ?, 'STAFF', ?, 'ACTIVE', ?, 1, 0, 0, ?)
                """,
                (uid, username, display_name, phone, store_code, pw, created),
            )
            # 确保角色权限
            for perm in ("asset:read", "asset:download", "task:claim", "assistant:use"):
                conn.execute(
                    "INSERT OR IGNORE INTO role_permissions (role_code, perm_code) VALUES ('STAFF', ?)",
                    (perm,),
                )
            print(f"  员工 {uid} {display_name} ({phone}) 密码: Staff12345")

    print("\nDemo 种子数据写入完成。")
    print("管理员: admin / Admin12345（由 bootstrap 创建，首次启动已存在）")
    print("员工账号密码均为: Staff12345")


if __name__ == "__main__":
    run()
