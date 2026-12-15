"""Data access layer shared by MySQL (production) and SQLite (dev / tests).

The table definitions live in :mod:`app.schema`; this module only connects,
creates / versions the schema, and offers a few dialect-neutral helpers:

- ``?`` placeholders everywhere (translated to ``%s`` for PyMySQL);
- ``INSERT OR IGNORE`` / ``INSERT OR REPLACE`` (translated for MySQL);
- rows come back as ``dict``-like objects in both drivers;
- ``paginate`` pushes paging into SQL (``COUNT(*)`` + ``LIMIT/OFFSET``).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import pymysql
from pymysql.constants import FIELD_TYPE
from pymysql.converters import conversions
from pymysql.cursors import DictCursor

from . import config, context
from .schema import SCHEMA_VERSION, mysql_ddl, sqlite_ddl
from .timeutil import now, now_str


def _mysql_datetime(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8")
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


MYSQL_CONV = conversions.copy()
MYSQL_CONV[FIELD_TYPE.DATETIME] = _mysql_datetime
MYSQL_CONV[FIELD_TYPE.TIMESTAMP] = _mysql_datetime


class DbConnection:
    """Thin facade that hides the sqlite3 / PyMySQL differences."""

    def __init__(self, raw: Any, driver: str) -> None:
        self.raw = raw
        self.driver = driver

    @property
    def is_mysql(self) -> bool:
        return self.driver == "mysql"

    @staticmethod
    def _mysql_sql(sql: str) -> str:
        text = sql.replace("%", "%%").replace("?", "%s")
        text = re.sub(r"^\s*INSERT\s+OR\s+IGNORE", "INSERT IGNORE", text, flags=re.IGNORECASE)
        text = re.sub(r"^\s*INSERT\s+OR\s+REPLACE", "REPLACE", text, flags=re.IGNORECASE)
        return text

    def execute(self, sql: str, params: Sequence[Any] = ()):
        if self.is_mysql:
            cursor = self.raw.cursor()
            cursor.execute(self._mysql_sql(sql), tuple(params))
            return cursor
        return self.raw.execute(sql, tuple(params))

    def executemany(self, sql: str, seq: Iterable[Sequence[Any]]) -> None:
        items = [tuple(p) for p in seq]
        if not items:
            return
        if self.is_mysql:
            self.raw.cursor().executemany(self._mysql_sql(sql), items)
        else:
            self.raw.executemany(sql, items)

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict | None:
        found = self.execute(sql, params).fetchone()
        return dict(found) if found is not None else None

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        return [dict(item) for item in self.execute(sql, params).fetchall()]

    def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        found = self.execute(sql, params).fetchone()
        if found is None:
            return None
        return next(iter(dict(found).values()))

    def insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run an INSERT and return the auto-increment id."""
        return int(self.execute(sql, params).lastrowid or 0)

    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        self.raw.rollback()

    def close(self) -> None:
        self.raw.close()


# ---------------------------------------------------------------- connect


def _connect_mysql(database: str | None, **extra: Any):
    return pymysql.connect(
        host=config.MYSQL_HOST,
        port=config.MYSQL_PORT,
        user=config.MYSQL_USER,
        password=config.MYSQL_PASSWORD,
        database=database,
        charset=config.MYSQL_CHARSET,
        connect_timeout=10,
        **extra,
    )


def _ensure_mysql_database() -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", config.MYSQL_DATABASE):
        raise RuntimeError("ASSETHUB_MYSQL_DATABASE 只能包含字母、数字、下划线和连字符")
    try:  # least-privilege users can skip CREATE DATABASE when it already exists
        _connect_mysql(config.MYSQL_DATABASE).close()
        return
    except pymysql.err.OperationalError as exc:
        if not exc.args or exc.args[0] != 1049:  # 1049 = unknown database
            raise RuntimeError("无法连接 MySQL，请检查 ASSETHUB_MYSQL_HOST/PORT/USER/PASSWORD/DATABASE") from exc
    try:
        server = _connect_mysql(None, autocommit=True)
    except pymysql.MySQLError as exc:
        raise RuntimeError("无法连接 MySQL，请检查 ASSETHUB_MYSQL_HOST/PORT/USER/PASSWORD") from exc
    try:
        with server.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{config.MYSQL_DATABASE}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    except pymysql.MySQLError as exc:
        raise RuntimeError(f"数据库 {config.MYSQL_DATABASE} 不存在，且当前账号没有建库权限") from exc
    finally:
        server.close()


def _open() -> DbConnection:
    if config.DB_DRIVER == "mysql":
        raw = _connect_mysql(config.MYSQL_DATABASE, cursorclass=DictCursor, conv=MYSQL_CONV, autocommit=False)
        return DbConnection(raw, "mysql")
    # check_same_thread=False: async endpoints and their threadpool dependencies
    # may touch the same per-request connection.
    raw = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    return DbConnection(raw, "sqlite")


@contextmanager
def get_conn() -> Iterator[DbConnection]:
    conn = _open()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_db() -> Iterator[DbConnection]:
    """FastAPI dependency: one transaction per request."""
    with get_conn() as conn:
        yield conn


# ---------------------------------------------------------------- schema


def _existing_tables(conn: DbConnection) -> set[str]:
    if conn.is_mysql:
        found = conn.all("SELECT table_name AS name FROM information_schema.tables WHERE table_schema = DATABASE()")
    else:
        found = conn.all("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    return {str(item["name"]) for item in found}


def get_meta(conn: DbConnection, key: str) -> str | None:
    return conn.scalar("SELECT meta_value FROM meta WHERE meta_key = ?", (key,))


def set_meta(conn: DbConnection, key: str, value: str) -> None:
    conn.execute("DELETE FROM meta WHERE meta_key = ?", (key,))
    conn.execute("INSERT INTO meta (meta_key, meta_value) VALUES (?, ?)", (key, value))


def _stored_version(conn: DbConnection, tables: set[str]) -> str | None:
    if "meta" not in tables:
        return None
    try:
        return get_meta(conn, "schema_version")
    except (sqlite3.Error, pymysql.MySQLError):  # pre-v4 meta used other column names
        return None


def _retire_legacy_schema() -> None:
    """An older schema is never patched in place: SQLite files are set aside
    (renamed, nothing deleted), MySQL tables are dropped only on explicit opt-in."""
    with get_conn() as conn:
        tables = _existing_tables(conn)
        if not tables:
            return
        version = _stored_version(conn, tables)
        if version == SCHEMA_VERSION:
            return
        if conn.is_mysql:
            if not config.DB_RESET:
                raise RuntimeError(
                    f"数据库 {config.MYSQL_DATABASE} 中是旧版表结构（版本 {version or '未知'}），"
                    "确认可丢弃后设置 ASSETHUB_DB_RESET=true 重启以重建"
                )
            conn.execute("SET FOREIGN_KEY_CHECKS = 0")
            try:
                for name in sorted(tables):
                    conn.execute(f"DROP TABLE IF EXISTS `{name}`")
            finally:
                conn.execute("SET FOREIGN_KEY_CHECKS = 1")
            return
    stamp = now().strftime("%Y%m%d%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        source = config.DB_PATH.with_name(config.DB_PATH.name + suffix)
        if source.exists():
            source.rename(config.DATA_DIR / f"assethub.legacy-{stamp}.db{suffix}")
    if config.OBJECT_DIR.exists() and any(config.OBJECT_DIR.iterdir()):
        shutil.move(str(config.OBJECT_DIR), str(config.DATA_DIR / f"objects.legacy-{stamp}"))
        config.OBJECT_DIR.mkdir(parents=True, exist_ok=True)


def init_db() -> None:
    config.ensure_dirs()
    if config.DB_DRIVER not in {"sqlite", "mysql"}:
        raise RuntimeError("ASSETHUB_DB_DRIVER 只支持 sqlite 或 mysql")
    if config.DB_DRIVER == "mysql":
        _ensure_mysql_database()
    _retire_legacy_schema()
    with get_conn() as conn:
        if not conn.is_mysql:
            conn.execute("PRAGMA journal_mode=WAL")
        for statement in mysql_ddl() if conn.is_mysql else sqlite_ddl():
            conn.execute(statement)
        set_meta(conn, "schema_version", SCHEMA_VERSION)
        from .bootstrap import ensure_baseline

        ensure_baseline(conn)
    if config.SEED_DEMO:
        from .seed import seed_if_empty

        seed_if_empty()


# ---------------------------------------------------------------- query helpers


def placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


LIKE_ESCAPE = "ESCAPE '!'"
"""Append after ``LIKE ?``. ``!`` instead of a backslash: MySQL treats ``\\`` inside a
string literal as an escape, so ``ESCAPE '\\'`` is a syntax error there but fine on SQLite."""


def like_pattern(keyword: str) -> str:
    """Escape a user keyword for ``LIKE ? ESCAPE '!'`` (see ``LIKE_ESCAPE``), substring match."""
    escaped = keyword.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def paginate(
    conn: DbConnection,
    select_sql: str,
    params: Sequence[Any],
    *,
    page: int,
    page_size: int,
    order_by: str,
) -> dict[str, Any]:
    """Database-side paging. ``order_by`` must come from code, never from input."""
    total = conn.scalar(f"SELECT COUNT(*) AS total FROM ({select_sql}) counted", params) or 0
    items = conn.all(
        f"{select_sql} ORDER BY {order_by} LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size),
    )
    return {"items": items, "total": int(total), "page": page, "pageSize": page_size}


# ---------------------------------------------------------------- identifiers


def luhn_digit(digits: str) -> str:
    """Luhn check digit for a payload of decimal digits."""
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 0:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return str((10 - total % 10) % 10)


def _daily_code(conn: DbConnection, table: str, column: str, prefix: str, check_digit: bool) -> str:
    """``{prefix}{yyMMdd}{4-digit daily sequence}[check digit]``."""
    stamp = now().strftime("%y%m%d")
    head = f"{prefix}{stamp}"
    last = conn.scalar(
        f"SELECT {column} FROM {table} WHERE {column} LIKE ? ORDER BY {column} DESC LIMIT 1",
        (f"{head}%",),
    )
    seq = int(str(last)[len(head) : len(head) + 4]) + 1 if last else 1
    if seq > 9999:
        raise RuntimeError(f"{table} 当日编号已用尽")
    body = f"{stamp}{seq:04d}"
    return f"{prefix}{body}{luhn_digit(body) if check_digit else ''}"


def new_asset_id(conn: DbConnection) -> str:
    return _daily_code(conn, "assets", "asset_id", "AS", check_digit=True)


def is_valid_asset_id(value: str) -> bool:
    if not re.fullmatch(r"AS\d{11}", value or ""):
        return False
    return luhn_digit(value[2:12]) == value[12]


def new_task_id(conn: DbConnection) -> str:
    return _daily_code(conn, "tasks", "task_id", "TK", check_digit=False)


def new_user_id(conn: DbConnection) -> str:
    last = conn.scalar("SELECT user_id FROM users WHERE user_id LIKE 'U%' ORDER BY user_id DESC LIMIT 1")
    number = int(str(last)[1:]) + 1 if last and str(last)[1:].isdigit() else 1
    return f"U{number:06d}"


def random_token(size: int = 32) -> str:
    return secrets.token_urlsafe(size)


def hash_token(token: str) -> str:
    """Sessions and file tickets store only this digest, never the raw token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- audit


def write_audit(
    conn: DbConnection,
    *,
    action: str,
    operator: dict | None,
    target_type: str,
    target_id: str | None = None,
    target_name: str | None = None,
    detail: dict | None = None,
    result: str = "SUCCESS",
    error_code: str | None = None,
) -> None:
    """Append one row to ``operation_logs``; request id / IP come from the request context."""
    operator = operator or {}
    conn.execute(
        """
        INSERT INTO operation_logs (
            request_id, operator_id, operator_name, role_code, action, target_type,
            target_id, target_name, detail, result, error_code, ip, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            context.request_id.get() or secrets.token_hex(8),
            operator.get("user_id"),
            operator.get("display_name") or operator.get("username") or "",
            operator.get("role_code") or "",
            action,
            target_type,
            target_id,
            (target_name or "")[:200] or None,
            json.dumps(detail or {}, ensure_ascii=False, default=str),
            result,
            error_code,
            context.client_ip.get(),
            now_str(),
        ),
    )
