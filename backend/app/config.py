"""Runtime configuration.

Every value can be overridden with an ``ASSETHUB_*`` environment variable or
``backend/.env``; real environment variables win over the file.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent  # backend/

try:  # backend/.env is optional
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env", override=False)
except ImportError:  # pragma: no cover - requirements installs it
    pass


def _env(name: str, default: str) -> str:
    value = os.getenv(f"ASSETHUB_{name}")
    return default if value is None or not value.strip() else value.strip()


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _bool(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() not in {"0", "false", "no", "off"}


# ---------------- 路径 ----------------
DATA_DIR = Path(_env("DATA_DIR", str(BASE_DIR / "data"))).resolve()
DB_PATH = DATA_DIR / "assethub.db"
OBJECT_DIR = DATA_DIR / "objects"  # LocalStorage 根目录
UPLOAD_DIR = DATA_DIR / "uploads"  # 分片暂存
CACHE_DIR = DATA_DIR / "cache"  # 缩略图等派生文件
TMP_DIR = DATA_DIR / "tmp"

# ---------------- 数据库 ----------------
DB_DRIVER = _env("DB_DRIVER", "sqlite").lower()
DB_RESET = _bool("DB_RESET", False)  # MySQL 遇到旧版表结构时是否允许删表重建
MYSQL_HOST = _env("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = _int("MYSQL_PORT", 3306)
MYSQL_USER = _env("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("ASSETHUB_MYSQL_PASSWORD", "")
MYSQL_DATABASE = _env("MYSQL_DATABASE", "asset_hub")
MYSQL_CHARSET = "utf8mb4"
SEED_DEMO = _bool("SEED_DEMO", False)  # 演示数据需显式开启；新版 seed 脚本迁移完成前保持关闭

# ---------------- 对象存储 ----------------
STORAGE_BACKEND = _env("STORAGE_BACKEND", "local").lower()  # local | s3
S3_ENDPOINT = _env("S3_ENDPOINT", "")
S3_REGION = _env("S3_REGION", "us-east-1")
S3_BUCKET = _env("S3_BUCKET", "asset-hub")
S3_ACCESS_KEY = _env("S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.getenv("ASSETHUB_S3_SECRET_KEY", "")

# ---------------- M1 账号与会话 ----------------
SESSION_TTL_HOURS = _int("SESSION_TTL_HOURS", 168)
LOGIN_MAX_FAILURES = _int("LOGIN_MAX_FAILURES", 5)
LOGIN_LOCK_MINUTES = _int("LOGIN_LOCK_MINUTES", 15)
PASSWORD_MIN_LENGTH = 8
COOKIE_NAME = "assethub_session"
COOKIE_SECURE = _bool("COOKIE_SECURE", False)
AUTH_MODE = _env("AUTH_MODE", "BOTH").upper()  # COOKIE | TOKEN | BOTH
ADMIN_USERNAME = _env("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ASSETHUB_ADMIN_PASSWORD") or "admin123"
CORS_ORIGINS = [
    origin.strip()
    for origin in _env(
        "CORS_ORIGINS",
        "http://localhost:5273,http://127.0.0.1:5273,http://localhost:4173,http://127.0.0.1:4173",
    ).split(",")
    if origin.strip()
]
APP_BASE_PATH = _env("BASE_PATH", "").rstrip("/")

# ---------------- M2 入库 ----------------
MAX_UPLOAD_BYTES = _int("MAX_UPLOAD_BYTES", 2 * 1024**3)
CHUNK_SIZE = _int("CHUNK_SIZE", 5 * 1024**2)
MIN_CHUNK_SIZE = 256 * 1024
MAX_CHUNK_SIZE = 32 * 1024**2
UPLOAD_TTL_HOURS = _int("UPLOAD_TTL_HOURS", 24)
MAX_ARCHIVE_BYTES = _int("MAX_ARCHIVE_BYTES", 512 * 1024**2)
MAX_ARCHIVE_ENTRIES = 2000
MAX_ARCHIVE_MEDIA = 100
BATCH_LIMIT = 100
JSON_MAX_BYTES = 1024 * 1024

# ---------------- M4 相似检测 ----------------
PHASH_THRESHOLD = _int("PHASH_THRESHOLD", 10)
DHASH_THRESHOLD = _int("DHASH_THRESHOLD", 12)

# ---------------- M5 索引 ----------------
TESSERACT_CMD = _env("TESSERACT_CMD", "tesseract")
OCR_LANG = _env("OCR_LANG", "chi_sim+eng")
INDEX_CHUNK_CHARS = 300
INDEX_CHUNK_OVERLAP = 50

# ---------------- M6 合规 ----------------
RISK_HIGH = 60
RISK_MEDIUM = 30

# ---------------- M7 文件票据 ----------------
PREVIEW_TTL_MINUTES = _int("PREVIEW_TTL_MINUTES", 30)
DOWNLOAD_TTL_MINUTES = _int("DOWNLOAD_TTL_MINUTES", 5)

# ---------------- M9 大模型网关（OpenAI 兼容） ----------------
LLM_BASE_URL = _env("LLM_BASE_URL", "").rstrip("/")  # 为空则始终走本地降级
LLM_API_KEY = os.getenv("ASSETHUB_LLM_API_KEY", "")
LLM_MODEL = _env("LLM_MODEL", "")
LLM_TIMEOUT_SECONDS = _int("LLM_TIMEOUT_SECONDS", 20)
LLM_BREAKER_FAILURES = _int("LLM_BREAKER_FAILURES", 3)
LLM_BREAKER_COOLDOWN_SECONDS = _int("LLM_BREAKER_COOLDOWN_SECONDS", 60)


def ensure_dirs() -> None:
    for path in (DATA_DIR, OBJECT_DIR, UPLOAD_DIR, CACHE_DIR, TMP_DIR):
        path.mkdir(parents=True, exist_ok=True)
