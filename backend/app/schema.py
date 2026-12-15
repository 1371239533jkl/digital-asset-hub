"""Single source of truth for the database schema.

Tables are declared once with a tiny column DSL and rendered to DDL for
MySQL (production) or SQLite (development / automated tests), so the two
dialects can no longer drift apart.

Conventions
- Date-times are stored as ``YYYY-MM-DD HH:MM:SS`` (Beijing time); MySQL uses
  DATETIME, SQLite TEXT. Both compare correctly as strings.
- Booleans are 0/1 integers.
- JSON payloads are stored in TEXT columns.
"""

from __future__ import annotations

from dataclasses import dataclass

SCHEMA_VERSION = "4"


@dataclass(frozen=True)
class Col:
    name: str
    kind: str  # id | str | text | int | bigint | bool | datetime
    length: int = 0
    nullable: bool = False
    default: object = None
    binary: bool = False  # case/width-sensitive comparison in MySQL


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Col, ...]
    primary_key: tuple[str, ...] = ()
    unique: tuple[tuple[str, ...], ...] = ()
    indexes: tuple[tuple[str, ...], ...] = ()
    comment: str = ""


def id_() -> Col:
    return Col("id", "id")


def s(name: str, length: int, *, null: bool = False, default: object = None, binary: bool = False) -> Col:
    return Col(name, "str", length, null, default, binary)


def text(name: str, *, null: bool = False) -> Col:
    return Col(name, "text", nullable=null)


def i(name: str, *, null: bool = False, default: object = None) -> Col:
    return Col(name, "int", nullable=null, default=default)


def bi(name: str, *, null: bool = False, default: object = None) -> Col:
    return Col(name, "bigint", nullable=null, default=default)


def b(name: str, default: bool = False) -> Col:
    return Col(name, "bool", default=1 if default else 0)


def dt(name: str, *, null: bool = False) -> Col:
    return Col(name, "datetime", nullable=null)


TABLES: tuple[Table, ...] = (
    Table("meta", (s("meta_key", 64), text("meta_value")), primary_key=("meta_key",)),
    # ---------------- M1 用户与权限 ----------------
    Table(
        "stores",
        (id_(), s("store_code", 32), s("name", 100), s("region", 50, default=""),
         s("status", 16, default="ACTIVE"), dt("created_at")),
        unique=(("store_code",),),
        comment="门店",
    ),
    Table(
        "roles",
        (s("role_code", 32), s("name", 50), s("description", 200, default=""), b("builtin", True)),
        primary_key=("role_code",),
        comment="角色",
    ),
    Table(
        "permissions",
        (s("perm_code", 64), s("name", 100), s("module", 32)),
        primary_key=("perm_code",),
        comment="权限点",
    ),
    Table(
        "role_permissions",
        (s("role_code", 32), s("perm_code", 64)),
        primary_key=("role_code", "perm_code"),
    ),
    Table(
        "users",
        (
            id_(), s("user_id", 32), s("username", 64), s("display_name", 64),
            s("phone", 20, null=True), s("role_code", 32), s("store_code", 32, null=True),
            s("status", 16, default="ACTIVE"), s("password_hash", 255),
            i("password_version", default=1), b("must_change_password"),
            i("failed_attempts", default=0), dt("locked_until", null=True),
            dt("created_at"), s("created_by", 32, null=True), dt("last_login_at", null=True),
        ),
        unique=(("user_id",), ("username",)),
        indexes=(("role_code",), ("store_code",), ("phone",)),
        comment="账号",
    ),
    Table(
        "sessions",
        (
            s("token_hash", 64), s("user_id", 32), i("password_version"),
            s("user_agent", 255, default=""), s("ip", 64, default=""),
            dt("created_at"), dt("last_seen_at"), dt("expires_at"),
        ),
        primary_key=("token_hash",),
        indexes=(("user_id",),),
        comment="登录会话（只存令牌哈希）",
    ),
    # ---------------- M3 素材管理 ----------------
    Table(
        "categories",
        (id_(), s("code", 32), s("name", 50), i("sort_order", default=0), b("enabled", True), dt("created_at")),
        unique=(("code",),),
        comment="素材分类",
    ),
    Table(
        "assets",
        (
            id_(), s("asset_id", 20), s("name", 200), text("description"),
            s("asset_type", 16), s("category_code", 32), s("mime_type", 100), bi("file_size"),
            s("sha256", 64), s("storage_key", 255), s("original_filename", 255),
            i("width", null=True), i("height", null=True), i("duration_ms", null=True),
            s("status", 16), i("risk_score", default=0), s("risk_level", 8, default="NONE"),
            s("index_status", 16, default="PENDING"), s("parent_id", 20, null=True),
            s("created_by", 32), dt("created_at"), dt("updated_at"),
            dt("published_at", null=True), dt("deleted_at", null=True),
        ),
        unique=(("asset_id",),),
        indexes=(("sha256",), ("status", "deleted_at"), ("category_code",), ("parent_id",), ("created_at",)),
        comment="素材（文件本体在对象存储，库内只存路径与元数据）",
    ),
    Table(
        "asset_tags",
        (s("asset_id", 20), s("tag", 32)),
        primary_key=("asset_id", "tag"),
        indexes=(("tag",),),
    ),
    # ---------------- M2 素材入库 ----------------
    Table(
        "upload_sessions",
        (
            id_(), s("upload_id", 40), s("user_id", 32), s("filename", 255), bi("declared_size"),
            s("declared_sha256", 64, null=True), s("mime_type", 100), s("asset_type", 16),
            i("chunk_size"), i("total_chunks"), s("status", 16), s("temp_key", 255),
            s("sha256", 64, null=True), bi("size", null=True), text("precheck_json", null=True),
            s("asset_id", 20, null=True), s("error_code", 64, null=True),
            dt("created_at"), dt("updated_at"), dt("expires_at"),
        ),
        unique=(("upload_id",),),
        indexes=(("user_id", "status"),),
        comment="上传会话",
    ),
    Table(
        "upload_chunks",
        (s("upload_id", 40), i("chunk_index"), i("size"), s("md5", 32), dt("received_at")),
        primary_key=("upload_id", "chunk_index"),
        comment="已接收分片（断点续传依据）",
    ),
    # ---------------- M4 相似与重复检测 ----------------
    Table(
        "asset_fingerprints",
        (
            s("asset_id", 20), s("phash", 16), s("dhash", 16),
            i("p0"), i("p1"), i("p2"), i("p3"), dt("computed_at"),
        ),
        primary_key=("asset_id",),
        indexes=(("p0",), ("p1",), ("p2",), ("p3",)),
        comment="图片感知指纹（pHash 拆 4 段做多索引哈希）",
    ),
    Table(
        "duplicate_groups",
        (
            id_(), s("kind", 16), s("status", 16, default="PENDING"), s("keep_asset_id", 20, null=True),
            s("reviewed_by", 32, null=True), dt("reviewed_at", null=True), s("note", 200, default=""),
            dt("created_at"), dt("updated_at"),
        ),
        indexes=(("status",),),
        comment="重复 / 相似组",
    ),
    Table(
        "duplicate_members",
        (i("group_id"), s("asset_id", 20), i("phash_distance", default=0), i("dhash_distance", default=0), b("is_keep")),
        primary_key=("group_id", "asset_id"),
        indexes=(("asset_id",),),
    ),
    Table(
        "duplicate_whitelist",
        (s("asset_a", 20), s("asset_b", 20), s("created_by", 32), dt("created_at")),
        primary_key=("asset_a", "asset_b"),
        comment="人工判定“不是重复”的素材对",
    ),
    # ---------------- M5 内容索引与检索 ----------------
    Table(
        "asset_chunks",
        (
            id_(), s("asset_id", 20), i("seq"), s("field", 16), text("content"),
            i("start_offset"), i("end_offset"), i("token_count", default=0),
        ),
        indexes=(("asset_id",),),
        comment="内容切片",
    ),
    Table(
        "index_terms",
        (s("term", 32, binary=True), bi("chunk_id"), i("tf")),
        primary_key=("term", "chunk_id"),
        indexes=(("chunk_id",),),
        comment="倒排索引",
    ),
    # ---------------- M6 内容合规检测 ----------------
    Table(
        "forbidden_terms",
        (
            id_(), s("term", 64, binary=True), s("category", 32, default="GENERAL"), i("severity", default=3),
            b("enabled", True), s("created_by", 32, null=True), dt("created_at"),
        ),
        unique=(("term",),),
        comment="违禁词",
    ),
    Table(
        "term_variants",
        (
            id_(), i("term_id"), s("variant", 64, binary=True), s("source", 16), s("status", 16),
            s("created_by", 32, null=True), s("reviewed_by", 32, null=True),
            dt("created_at"), dt("reviewed_at", null=True),
        ),
        unique=(("term_id", "variant"),),
        indexes=(("status",),),
        comment="违禁词变体（候选需人工确认）",
    ),
    Table(
        "compliance_results",
        (
            s("asset_id", 20), i("score"), s("level", 8), i("hit_count"),
            s("review_status", 16), dt("checked_at"),
        ),
        primary_key=("asset_id",),
        indexes=(("review_status",),),
    ),
    Table(
        "compliance_hits",
        (
            id_(), s("asset_id", 20), i("term_id"), i("variant_id", null=True), s("term", 64),
            s("matched_text", 128), s("field", 16), i("start_offset"), i("end_offset"), i("severity"),
            s("context", 255, default=""), s("verdict", 16, default="PENDING"),
            s("reviewed_by", 32, null=True), dt("reviewed_at", null=True), dt("created_at"),
        ),
        indexes=(("asset_id",), ("verdict",), ("created_at",)),
        comment="合规命中（含位置，供人工复核）",
    ),
    Table(
        "precheck_records",
        (
            id_(), s("upload_id", 40), s("user_id", 32), s("filename", 255), i("exact_duplicates"),
            i("similar_duplicates"), i("risk_score"), s("risk_level", 8), b("blocked"),
            s("decision", 16, default="PENDING"), dt("created_at"), dt("decided_at", null=True),
        ),
        indexes=(("created_at",), ("upload_id",)),
        comment="入库预检记录（拦截量统计来源）",
    ),
    # ---------------- M7 任务与下载 ----------------
    Table(
        "tasks",
        (
            id_(), s("task_id", 20), s("title", 100), text("content"), s("status", 16),
            s("store_scope", 8, default="ALL"), dt("published_at", null=True), dt("deadline_at", null=True),
            s("created_by", 32), dt("created_at"), dt("updated_at"),
        ),
        unique=(("task_id",),),
        indexes=(("status",),),
        comment="任务 / 活动包",
    ),
    Table(
        "task_assets",
        (s("task_id", 20), s("asset_id", 20), i("sort_order", default=0)),
        primary_key=("task_id", "asset_id"),
        indexes=(("asset_id",),),
    ),
    Table(
        "task_stores",
        (s("task_id", 20), s("store_code", 32)),
        primary_key=("task_id", "store_code"),
    ),
    Table(
        "claims",
        (s("task_id", 20), s("user_id", 32), s("store_code", 32, null=True), dt("claimed_at")),
        primary_key=("task_id", "user_id"),
        indexes=(("user_id",),),
        comment="任务领取",
    ),
    Table(
        "file_tickets",
        (
            s("token_hash", 64), s("kind", 16), s("asset_id", 20, null=True), s("task_id", 20, null=True),
            s("user_id", 32), i("password_version"), dt("created_at"), dt("expires_at"), dt("used_at", null=True),
        ),
        primary_key=("token_hash",),
        indexes=(("user_id",), ("expires_at",)),
        comment="短时文件票据（预览 / 下载 / 活动包打包下载）",
    ),
    Table(
        "download_logs",
        (
            id_(), s("asset_id", 20), s("asset_name", 200), s("task_id", 20, null=True),
            s("user_id", 32), s("user_name", 64), s("store_code", 32, null=True),
            s("ip", 64, default=""), s("user_agent", 255, default=""), dt("created_at"),
        ),
        indexes=(("created_at",), ("user_id",), ("asset_id",), ("store_code",)),
        comment="下载留痕",
    ),
    # ---------------- M8 审计 ----------------
    Table(
        "operation_logs",
        (
            id_(), s("request_id", 64), s("operator_id", 32, null=True), s("operator_name", 64, default=""),
            s("role_code", 32, default=""), s("action", 48), s("target_type", 32),
            s("target_id", 40, null=True), s("target_name", 200, null=True), text("detail"),
            s("result", 16), s("error_code", 64, null=True), s("ip", 64, default=""), dt("created_at"),
        ),
        indexes=(("created_at",), ("target_type", "target_id"), ("operator_id",), ("action",)),
        comment="操作日志",
    ),
    # ---------------- M9 AI 助手 ----------------
    Table(
        "llm_usage",
        (
            id_(), s("user_id", 32), s("feature", 32), s("provider", 32), s("model", 64),
            i("prompt_tokens", default=0), i("completion_tokens", default=0), i("latency_ms", default=0),
            s("status", 16), b("fallback"), s("error_code", 64, null=True), i("masked_count", default=0),
            dt("created_at"),
        ),
        indexes=(("created_at",), ("user_id",)),
        comment="大模型调用用量",
    ),
)


TABLE_NAMES = tuple(table.name for table in TABLES)


def _default_sql(col: Col) -> str:
    if col.default is None:
        return ""
    if isinstance(col.default, str):
        escaped = col.default.replace("'", "''")
        return f" DEFAULT '{escaped}'"
    return f" DEFAULT {int(col.default)}"


def _sqlite_col(col: Col, inline_pk: bool) -> str:
    if col.kind == "id":
        return f"{col.name} INTEGER PRIMARY KEY AUTOINCREMENT"
    kind = {"str": "TEXT", "text": "TEXT", "datetime": "TEXT"}.get(col.kind, "INTEGER")
    null = "" if col.nullable else " NOT NULL"
    pk = " PRIMARY KEY" if inline_pk else ""
    return f"{col.name} {kind}{null}{_default_sql(col)}{pk}"


def _mysql_col(col: Col) -> str:
    if col.kind == "id":
        return f"`{col.name}` BIGINT NOT NULL AUTO_INCREMENT"
    kind = {
        "str": f"VARCHAR({col.length})" + (" COLLATE utf8mb4_bin" if col.binary else ""),
        "text": "MEDIUMTEXT",
        "int": "INT",
        "bigint": "BIGINT",
        "bool": "TINYINT(1)",
        "datetime": "DATETIME",
    }[col.kind]
    # MySQL TEXT columns cannot carry literal defaults; the app always supplies them.
    null = "" if col.nullable else " NOT NULL"
    default = "" if col.kind == "text" else _default_sql(col)
    return f"`{col.name}` {kind}{null}{default}"


def _index_name(prefix: str, table: str, cols: tuple[str, ...]) -> str:
    return f"{prefix}_{table}_{'_'.join(cols)}"[:64]


def sqlite_ddl() -> list[str]:
    statements: list[str] = []
    for table in TABLES:
        has_id = any(col.kind == "id" for col in table.columns)
        single_pk = table.primary_key[0] if len(table.primary_key) == 1 else None
        parts = [_sqlite_col(col, col.name == single_pk) for col in table.columns]
        if len(table.primary_key) > 1 and not has_id:
            parts.append(f"PRIMARY KEY ({', '.join(table.primary_key)})")
        for cols in table.unique:
            parts.append(f"UNIQUE ({', '.join(cols)})")
        statements.append(f"CREATE TABLE IF NOT EXISTS {table.name} (\n  " + ",\n  ".join(parts) + "\n)")
        for cols in table.indexes:
            statements.append(
                f"CREATE INDEX IF NOT EXISTS {_index_name('idx', table.name, cols)} "
                f"ON {table.name} ({', '.join(cols)})"
            )
    return statements


def mysql_ddl() -> list[str]:
    statements: list[str] = []
    for table in TABLES:
        parts = [_mysql_col(col) for col in table.columns]
        if any(col.kind == "id" for col in table.columns):
            parts.append("PRIMARY KEY (`id`)")
        elif table.primary_key:
            parts.append("PRIMARY KEY (" + ", ".join(f"`{c}`" for c in table.primary_key) + ")")
        for cols in table.unique:
            parts.append(f"UNIQUE KEY `{_index_name('uq', table.name, cols)}` (" + ", ".join(f"`{c}`" for c in cols) + ")")
        for cols in table.indexes:
            parts.append(f"KEY `{_index_name('idx', table.name, cols)}` (" + ", ".join(f"`{c}`" for c in cols) + ")")
        comment = table.comment.replace("'", "''")
        statements.append(
            f"CREATE TABLE IF NOT EXISTS `{table.name}` (\n  " + ",\n  ".join(parts) + "\n) ENGINE=InnoDB "
            f"DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='{comment}'"
        )
    return statements


def markdown_doc() -> str:
    """Render the schema as Markdown tables (exported to docs/schema.md)."""
    lines = ["# 数据库表结构", "", f"> 由 `backend/app/schema.py` 生成，schema 版本 {SCHEMA_VERSION}。", ""]
    labels = {"id": "BIGINT 自增", "text": "TEXT", "int": "INT", "bigint": "BIGINT", "bool": "BOOL", "datetime": "DATETIME"}
    for table in TABLES:
        title = f"## {table.name}" + (f"（{table.comment}）" if table.comment else "")
        lines += [title, "", "| 字段 | 类型 | 可空 | 默认 |", "| --- | --- | --- | --- |"]
        for col in table.columns:
            kind = f"VARCHAR({col.length})" if col.kind == "str" else labels[col.kind]
            default = "" if col.default is None else str(col.default)
            lines.append(f"| {col.name} | {kind} | {'是' if col.nullable else ''} | {default} |")
        keys = []
        if table.primary_key:
            keys.append("主键 (" + ", ".join(table.primary_key) + ")")
        keys += ["唯一 (" + ", ".join(cols) + ")" for cols in table.unique]
        keys += ["索引 (" + ", ".join(cols) + ")" for cols in table.indexes]
        if keys:
            lines += ["", "；".join(keys)]
        lines.append("")
    return "\n".join(lines)
