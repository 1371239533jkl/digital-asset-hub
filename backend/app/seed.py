"""Seed the local database.

The demo dataset mirrors the frontend mock (15 assets, 4 tasks, accounts,
logs) but stores real files so previews and downloads work end to end.
"""

import shutil
import uuid
from pathlib import Path

from . import config
from .db import DbConnection, add_operation, get_conn, new_asset_id, next_user_id
from .media import (
    generate_demo_jpeg,
    generate_demo_video,
    make_demo_zip,
)
from .security import hash_password, password_fingerprint, revoke_user, verify_password
from .services import expand_archive, insert_asset, relative_path
from .timeutil import now_str

ASSET_SEEDS = [
    ("2026 情人节主视觉 A", "ARCHIVE", "CAMPAIGN", "PUBLISHED", "2026-10-18 09:12:00"),
    ("星耀系列戒指 白底图", "IMAGE", "IMAGE", "PUBLISHED", "2026-10-17 14:20:00"),
    ("玫瑰金系列 短视频 15s", "VIDEO", "VIDEO", "PUBLISHED", "2026-10-16 11:05:00"),
    ("品牌标识规范 2026", "ARCHIVE", "COMPANY", "PUBLISHED", "2026-10-15 16:40:00"),
    ("中秋活动通栏长图", "ARCHIVE", "CAMPAIGN", "PUBLISHED", "2026-10-12 10:00:00"),
    ("经典对戒 场景图 01", "IMAGE", "IMAGE", "PUBLISHED", "2026-10-11 13:30:00"),
    ("门店开业物料包", "ARCHIVE", "CAMPAIGN", "PUBLISHED", "2026-10-10 09:00:00"),
    ("珍珠系列 产品视频", "VIDEO", "VIDEO", "PUBLISHED", "2026-10-09 17:15:00"),
    ("公司简介 2026 版", "IMAGE", "COMPANY", "PUBLISHED", "2026-10-08 08:45:00"),
    ("国庆活动主视觉", "IMAGE", "CAMPAIGN", "OFFLINE", "2026-09-28 10:00:00"),
    ("七夕限定海报", "IMAGE", "CAMPAIGN", "DRAFT", None),
    ("项链系列 细节图集", "IMAGE", "IMAGE", "PUBLISHED", "2026-10-06 15:20:00"),
    ("导购培训视频 第 3 讲", "VIDEO", "COMPANY", "PUBLISHED", "2026-10-05 09:30:00"),
    ("圣诞预热素材包", "ARCHIVE", "CAMPAIGN", "DRAFT", None),
    ("星耀系列培训包", "ARCHIVE", "CAMPAIGN", "PUBLISHED", "2026-10-12 15:00:00"),
]

TASK_SEEDS = [
    {
        "title": "情人节活动素材领取",
        "content": "请各门店在活动开始前下载主视觉与朋友圈素材，按指引统一更换门头海报。\n领取后请在小程序内上传门店落地照片，便于总部复盘。",
        "published_at": "2026-10-18 09:30:00",
        "deadline_at": None,
        "asset_index": 0,
        "claim_count": 12,
    },
    {
        "title": "中秋门店氛围布置素材",
        "content": "包含门头贴、柜台立牌与朋友圈九宫格，打印前请确认尺寸与出血位。",
        "published_at": "2026-10-15 10:00:00",
        "deadline_at": "2026-10-20 23:59:59",
        "asset_index": 4,
        "claim_count": 8,
    },
    {
        "title": "新品「星耀」系列培训包",
        "content": "含产品视频、卖点手册与话术，请组织店员在 3 日内完成学习并反馈。",
        "published_at": "2026-10-12 16:00:00",
        "deadline_at": None,
        "asset_index": 14,
        "claim_count": 5,
    },
    {
        "title": "门店开业物料包（华东区）",
        "content": "华东区新开门店专用，含易拉宝、地贴与手提袋设计稿，请按门店实际尺寸取用。",
        "published_at": "2026-10-10 11:20:00",
        "deadline_at": None,
        "asset_index": 6,
        "claim_count": 3,
    },
]

CLAIM_PEOPLE = [
    ("陈晓雯", "13711112222", "上海静安嘉里中心店"),
    ("李梦瑶", "13711113333", "北京国贸店"),
    ("王思远", "13711114444", "广州天河城店"),
    ("赵雨桐", "13711115555", "深圳万象城店"),
    ("周子墨", "13711116666", "杭州湖滨银泰店"),
    ("孙嘉怡", "13711117777", "成都春熙路店"),
    ("吴思彤", "13711118888", "南京德基广场店"),
    ("郑浩然", "13711119999", "武汉国际广场店"),
    ("冯雨欣", "13722220000", "西安中大国际店"),
    ("蒋子涵", "13722221111", "重庆解放碑店"),
    ("韩雪莹", "13722222222", "苏州中心店"),
    ("曹俊杰", "13722223333", "青岛万象城店"),
]

MIME = {"IMAGE": "image/jpeg", "VIDEO": "video/mp4"}
EXT = {"IMAGE": ".jpg", "VIDEO": ".mp4"}


def _ensure_review_user(conn: DbConnection) -> None:
    row = conn.execute("SELECT * FROM users WHERE user_id = 'REVIEW'").fetchone()
    password_hash = hash_password(config.REVIEW_PASSWORD)
    fingerprint = password_fingerprint(password_hash)
    if row is None:
        conn.execute(
            """
            INSERT INTO users (
                user_id, username, display_name, phone, role, store_id, store_name,
                status, password_hash, password_fingerprint, must_change_password,
                is_super_admin, employee_id, created_at
            ) VALUES ('REVIEW', ?, '审核预览', NULL, 'REVIEW', NULL, NULL, 'ACTIVE', ?, ?, 0, 0, NULL, ?)
            """,
            (config.REVIEW_USERNAME, password_hash, fingerprint, now_str()),
        )
        return
    if row["username"] != config.REVIEW_USERNAME or not verify_password(config.REVIEW_PASSWORD, row["password_hash"]):
        conn.execute(
            "UPDATE users SET username = ?, password_hash = ?, password_fingerprint = ? WHERE user_id = 'REVIEW'",
            (config.REVIEW_USERNAME, password_hash, fingerprint),
        )
        revoke_user(conn, "REVIEW")


def _ensure_super_admin(conn: DbConnection) -> None:
    row = conn.execute("SELECT 1 FROM users WHERE role = 'ADMIN' AND is_super_admin = 1").fetchone()
    if row:
        return
    password_hash = hash_password(config.ADMIN_PASSWORD)
    conn.execute(
        """
        INSERT INTO users (
            user_id, username, display_name, phone, role, store_id, store_name,
            status, password_hash, password_fingerprint, must_change_password,
            is_super_admin, employee_id, created_at
        ) VALUES ('ADMIN000001', ?, '林静怡', '13800000001', 'ADMIN', NULL, '总部素材组',
                  'ACTIVE', ?, ?, 0, 1, NULL, ?)
        """,
        (config.ADMIN_USERNAME, password_hash, password_fingerprint(password_hash), now_str()),
    )


def _seed_sub_admin(conn: DbConnection) -> None:
    if conn.execute("SELECT 1 FROM users WHERE username = 'ops'").fetchone():
        return
    password_hash = hash_password("ops123")
    user_id = next_user_id(conn, "ADMIN", 6)
    conn.execute(
        """
        INSERT INTO users (
            user_id, username, display_name, phone, role, store_id, store_name,
            status, password_hash, password_fingerprint, must_change_password,
            is_super_admin, employee_id, created_at
        ) VALUES (?, 'ops', '陈昊', '13800000002', 'ADMIN', NULL, '总部素材组',
                  'ACTIVE', ?, ?, 0, 0, NULL, '2026-10-01 09:30:00')
        """,
        (user_id, password_hash, password_fingerprint(password_hash)),
    )


def _seed_employees(conn: DbConnection) -> None:
    seeds = [
        {
            "user_id": "EMP00000001",
            "employee_id": "300465",
            "display_name": "陈晓雯",
            "phone": "13711112222",
            "store_id": "11",
            "store_name": "上海静安嘉里中心店",
            "status": "ACTIVE",
            "must_change": 0,
            "last_login": "2026-10-19 09:20:00",
            "password": "300465300465",
        },
        {
            "user_id": "EMP00000002",
            "employee_id": "300512",
            "display_name": "李文静",
            "phone": "13800138000",
            "store_id": "12",
            "store_name": "北京国贸店",
            "status": "ACTIVE",
            "must_change": 1,
            "last_login": "2026-10-18 15:05:00",
            "password": "300512300512",
        },
        {
            "user_id": "EMP00000003",
            "employee_id": "300778",
            "display_name": "王海涛",
            "phone": "13566668888",
            "store_id": "13",
            "store_name": "广州天河城店",
            "status": "DISABLED",
            "must_change": 0,
            "last_login": "2026-09-30 11:40:00",
            "password": "300778300778",
        },
        {
            "user_id": "EMP00000004",
            "employee_id": None,
            "display_name": "张敏",
            "phone": None,
            "store_id": "14",
            "store_name": "深圳万象城店",
            "status": "ACTIVE",
            "must_change": 1,
            "last_login": None,
            "password": "no-login-yet",
        },
    ]
    for seed in seeds:
        if conn.execute("SELECT 1 FROM users WHERE user_id = ?", (seed["user_id"],)).fetchone():
            continue
        password_hash = hash_password(seed["password"])
        conn.execute(
            """
            INSERT INTO users (
                user_id, username, display_name, phone, role, store_id, store_name,
                status, password_hash, password_fingerprint, must_change_password,
                is_super_admin, employee_id, created_at, last_login_at
            ) VALUES (?, NULL, ?, ?, 'EMPLOYEE', ?, ?, ?, ?, ?, ?, 0, ?, '2026-09-01 10:00:00', ?)
            """,
            (
                seed["user_id"],
                seed["display_name"],
                seed["phone"],
                seed["store_id"],
                seed["store_name"],
                seed["status"],
                password_hash,
                password_fingerprint(password_hash),
                seed["must_change"],
                seed["employee_id"],
                seed["last_login"],
            ),
        )


def _video_template() -> Path | None:
    path = config.CACHE_DIR / "demo-template.mp4"
    if path.exists():
        return path
    if generate_demo_video(path, seconds=1):
        return path
    return None


def _demo_files(video_template: Path | None) -> tuple[Path, Path]:
    image = config.TMP_DIR / "demo-image.jpg"
    video = config.TMP_DIR / "demo-video.mp4"
    generate_demo_jpeg(image, "演示素材")
    if video_template is not None:
        shutil.copyfile(video_template, video)
    else:
        video.write_bytes(b"demo video placeholder\n")
    return image, video


def _write_media(path: Path, label: str, asset_type: str, video_template: Path | None) -> int:
    if asset_type == "IMAGE":
        generate_demo_jpeg(path, label)
    else:
        if video_template is not None:
            shutil.copyfile(video_template, path)
        else:
            path.write_bytes(b"demo video placeholder\n")
    return path.stat().st_size


def _archive_entries(
    name: str,
    asset_type: str,
    category: str,
    video_template: Path | None,
) -> list[tuple[str, Path]]:
    base = config.TMP_DIR / f"zip-{uuid.uuid4().hex}"
    base.mkdir(parents=True, exist_ok=True)
    entries: list[tuple[str, Path]] = []
    if asset_type == "IMAGE":
        images, videos = 5, 0
    elif asset_type == "VIDEO":
        images, videos = 0, 3
    else:
        images, videos = 4, (1 if video_template is not None else 0)
    for index in range(images):
        path = base / f"{index}.jpg"
        generate_demo_jpeg(path, f"{name} 图 {index + 1}")
        entries.append((f"{name}-主视觉 {index + 1:02d}.jpg", path))
    for index in range(videos):
        path = base / f"v{index}.mp4"
        if video_template is not None:
            shutil.copyfile(video_template, path)
        else:
            path.write_bytes(b"demo video placeholder\n")
        entries.append((f"{name}-门店短视频 {index + 1}.mp4", path))
    return entries


def _seed_assets(conn: DbConnection, video_template: Path | None) -> dict[int, dict]:
    created: dict[int, dict] = {}
    for index in reversed(range(len(ASSET_SEEDS))):
        name, asset_type, category, status, published_at = ASSET_SEEDS[index]
        asset_id = new_asset_id(conn)
        source_dir = config.OBJECT_DIR / "demo" / asset_id
        source_dir.mkdir(parents=True, exist_ok=True)
        if asset_type == "ARCHIVE":
            temp_entries = _archive_entries(name, asset_type, category, video_template)
            archive_path = source_dir / f"{name}.zip"
            make_demo_zip(archive_path, temp_entries)
            for _, path in temp_entries:
                path.unlink(missing_ok=True)
            mime_type = "application/zip"
            filename = f"{name}.zip"
        else:
            filename = f"{name}{EXT[asset_type]}"
            media_path = source_dir / filename
            _write_media(media_path, name, asset_type, video_template)
            archive_path = media_path
            mime_type = MIME[asset_type]
        row = insert_asset(
            conn,
            asset_id=asset_id,
            name=name,
            asset_type=asset_type,
            category_code=category,
            mime_type=mime_type,
            file_size=archive_path.stat().st_size,
            status=status,
            original_filename=filename,
            file_path=relative_path(archive_path),
            published_at=published_at if status in {"PUBLISHED", "OFFLINE"} else None,
        )
        created[index] = row
    return created


def _seed_tasks(conn: DbConnection, assets: dict[int, dict]) -> dict[int, dict]:
    tasks: dict[int, dict] = {}
    for index in reversed(range(len(TASK_SEEDS))):
        seed = TASK_SEEDS[index]
        asset = assets[seed["asset_index"]]
        cursor = conn.execute(
            """
            INSERT INTO tasks (title, content, published_at, deadline_at, asset_id, request_id, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'ADMIN000001', ?)
            """,
            (
                seed["title"],
                seed["content"],
                seed["published_at"],
                seed["deadline_at"],
                asset["asset_id"],
                f"seed:task-{index + 1}",
                seed["published_at"],
            ),
        )
        task_id = str(cursor.lastrowid)
        conn.execute("UPDATE assets SET task_id = ? WHERE asset_id = ?", (task_id, asset["asset_id"]))
        tasks[index] = dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
    return tasks


def _seed_claims(conn: DbConnection, tasks: dict[int, dict]) -> None:
    for index, seed in enumerate(TASK_SEEDS):
        task = tasks[index]
        task_id = str(task["id"])
        count = seed["claim_count"]
        for person_index in range(min(count, len(CLAIM_PEOPLE))):
            name, phone, store = CLAIM_PEOPLE[person_index]
            user_id = f"EMP{person_index + 1:08d}"
            claimed_at = f"{seed['published_at'][:11]}{10 + person_index:02d}:24:00"
            conn.execute(
                """
                INSERT OR IGNORE INTO claims (task_id, user_id, display_name, phone, store_name, claimed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, user_id, name, phone, store, claimed_at),
            )


def _seed_download_logs(conn: DbConnection, assets: dict[int, dict]) -> None:
    for index, (name, phone, store) in enumerate(CLAIM_PEOPLE[:6]):
        asset = assets[index % 8]
        conn.execute(
            """
            INSERT OR IGNORE INTO download_logs (
                asset_id, asset_name, user_id, display_name, store_name,
                request_id, storage_provider, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'OSS', ?)
            """,
            (
                asset["asset_id"],
                asset["name"],
                f"EMP{index + 1:08d}",
                name,
                store,
                f"download:demo-{1000 + index}",
                f"2026-10-19 {9 + index:02d}:15:00",
            ),
        )


def _seed_operations(conn: DbConnection, assets: dict[int, dict], tasks: dict[int, dict]) -> None:
    operator = {"user_id": "ADMIN000001", "display_name": "林静怡"}
    for index in range(8):
        asset = assets[index]
        action = "UPLOAD" if index % 3 == 0 else ("PUBLISH" if index % 3 == 1 else "OFFLINE")
        add_operation(
            conn,
            action=action,
            operator=operator,
            target_type="ASSET",
            target_id=asset["asset_id"],
            target_name=asset["name"],
            request_id=f"op:demo-{2000 + index}",
            before_state="" if action == "UPLOAD" else "PUBLISHED",
            after_state="DRAFT" if action == "UPLOAD" else ("PUBLISHED" if action == "PUBLISH" else "OFFLINE"),
            result="FAILED" if index == 7 else "SUCCESS",
            error_code="OSS_TIMEOUT" if index == 7 else None,
            error_message="存储服务响应超时，请稍后重试" if index == 7 else None,
            locator={"bucket": config.BUCKET, "objectKey": asset["object_key"]},
        )
        conn.execute(
            "UPDATE operations SET operated_at = ? WHERE request_id = ?",
            (f"2026-10-{10 + index:02d} 15:30:00", f"op:demo-{2000 + index}"),
        )
    task = tasks[3]
    add_operation(
        conn,
        action="TASK_PUBLISH",
        operator=operator,
        target_type="TASK",
        target_id=str(task["id"]),
        target_name=task["title"],
        request_id="op:demo-3001",
        after_state="PUBLISHED",
    )
    conn.execute("UPDATE operations SET operated_at = '2026-10-25 10:12:00' WHERE request_id = 'op:demo-3001'")
    sub_admin = conn.execute("SELECT user_id FROM users WHERE username = 'ops'").fetchone()
    add_operation(
        conn,
        action="ACCOUNT_CREATE",
        operator=operator,
        target_type="ADMIN_ACCOUNT",
        target_id=sub_admin["user_id"] if sub_admin else None,
        target_name="ops",
        request_id="op:demo-3002",
        after_state="ACTIVE",
    )
    conn.execute("UPDATE operations SET operated_at = '2026-10-26 09:40:00' WHERE request_id = 'op:demo-3002'")


def _seed_demo(conn: DbConnection) -> None:
    video_template = _video_template()
    _seed_sub_admin(conn)
    _seed_employees(conn)
    assets = _seed_assets(conn, video_template)
    tasks = _seed_tasks(conn, assets)
    for index in range(len(ASSET_SEEDS)):
        asset = assets[index]
        if asset["asset_type"] == "ARCHIVE":
            parent = dict(conn.execute("SELECT * FROM assets WHERE asset_id = ?", (asset["asset_id"],)).fetchone())
            expand_archive(conn, parent, require_media=False)
    _seed_claims(conn, tasks)
    _seed_download_logs(conn, assets)
    _seed_operations(conn, assets, tasks)


def seed_if_empty() -> None:
    with get_conn() as conn:
        _ensure_review_user(conn)
        _ensure_super_admin(conn)
        if not config.SEED_DEMO:
            return
        seeded = conn.execute("SELECT 1 FROM meta WHERE `key` = 'demo_seeded'").fetchone()
        if seeded:
            return
        if conn.execute("SELECT COUNT(*) AS value FROM assets").fetchone()["value"] == 0:
            _seed_demo(conn)
        conn.execute("INSERT OR REPLACE INTO meta (`key`, `value`) VALUES ('demo_seeded', '1')")
