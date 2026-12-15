"""Object storage abstraction.

The database keeps only ``storage_key`` plus metadata; file bodies go through
:class:`ObjectStorage`. ``LocalStorage`` (default) writes under
``backend/data/objects``; ``S3Storage`` targets any S3-compatible service
(MinIO, OSS, COS) and needs ``boto3``.

Keys are relative, slash-separated and validated by :func:`check_key`, so a key
can never escape the storage root.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

from . import config

_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_KEY_RE = re.compile(rf"{_SEGMENT}(/{_SEGMENT})*")
_BLOCK = 1024 * 1024
OBJECT_KINDS = {"original", "preview", "thumb", "cover"}


class StorageError(RuntimeError):
    """Missing object, invalid key or misconfigured backend."""


def check_key(key: str) -> str:
    if not key or len(key) > 512 or not _KEY_RE.fullmatch(key):
        raise StorageError(f"非法的存储键：{key!r}")
    return key


def object_key(asset_id: str, kind: str, ext: str) -> str:
    """Stable layout ``{kind}/{yyMMdd}/{asset_id}.{ext}``; the date comes from the asset id."""
    if kind not in OBJECT_KINDS:
        raise StorageError(f"未知的对象类型：{kind}")
    clean_ext = re.sub(r"[^a-z0-9]", "", ext.lower())[:10] or "bin"
    day = asset_id[2:8] if asset_id[2:8].isdigit() else "misc"
    return check_key(f"{kind}/{day}/{asset_id}.{clean_ext}")


def _read_blocks(stream: Any, remaining: int | None, block: int) -> Iterator[bytes]:
    while remaining is None or remaining > 0:
        data = stream.read(block if remaining is None else min(block, remaining))
        if not data:
            return
        if remaining is not None:
            remaining -= len(data)
        yield data


class ObjectStorage(ABC):
    name = "abstract"

    @abstractmethod
    def put_file(self, key: str, source: Path, *, content_type: str | None = None, move: bool = False) -> int:
        """Store ``source`` under ``key`` and return the byte size; ``move`` consumes the source."""

    @abstractmethod
    def open(self, key: str) -> BinaryIO:
        """Readable binary stream; the caller closes it."""

    @abstractmethod
    def exists(self, key: str) -> bool: ...

    @abstractmethod
    def size(self, key: str) -> int: ...

    @abstractmethod
    def delete(self, key: str) -> None:
        """Remove the object; deleting a missing key is not an error."""

    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> int:
        fd, tmp = tempfile.mkstemp(dir=config.TMP_DIR)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            return self.put_file(key, Path(tmp), content_type=content_type, move=True)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def read_bytes(self, key: str) -> bytes:
        with closing(self.open(key)) as stream:
            return stream.read()

    def iter_range(self, key: str, start: int = 0, end: int | None = None, block: int = _BLOCK) -> Iterator[bytes]:
        """Yield bytes ``start..end`` inclusive (HTTP Range semantics)."""
        with closing(self.open(key)) as stream:
            stream.seek(start)
            yield from _read_blocks(stream, None if end is None else end - start + 1, block)

    @contextmanager
    def local_copy(self, key: str) -> Iterator[Path]:
        """A real file path for tools that need one (Pillow, ffmpeg, archive readers).

        The path is read-only by contract and only valid inside the ``with`` block.
        """
        fd, tmp = tempfile.mkstemp(dir=config.TMP_DIR, suffix=Path(key).suffix)
        try:
            with os.fdopen(fd, "wb") as out, closing(self.open(key)) as stream:
                shutil.copyfileobj(stream, out, _BLOCK)
            yield Path(tmp)
        finally:
            Path(tmp).unlink(missing_ok=True)


class LocalStorage(ObjectStorage):
    name = "local"

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()

    def path(self, key: str) -> Path:
        target = (self.root / check_key(key)).resolve()
        if not target.is_relative_to(self.root):
            raise StorageError(f"非法的存储键：{key!r}")
        return target

    def put_file(self, key: str, source: Path, *, content_type: str | None = None, move: bool = False) -> int:
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        if move:
            shutil.move(str(source), str(partial))
        else:
            shutil.copyfile(source, partial)
        os.replace(partial, target)  # readers never see a half-written object
        return target.stat().st_size

    def open(self, key: str) -> BinaryIO:
        try:
            return self.path(key).open("rb")
        except FileNotFoundError as exc:
            raise StorageError(f"对象不存在：{key}") from exc

    def exists(self, key: str) -> bool:
        return self.path(key).is_file()

    def size(self, key: str) -> int:
        try:
            return self.path(key).stat().st_size
        except FileNotFoundError as exc:
            raise StorageError(f"对象不存在：{key}") from exc

    def delete(self, key: str) -> None:
        self.path(key).unlink(missing_ok=True)

    @contextmanager
    def local_copy(self, key: str) -> Iterator[Path]:
        target = self.path(key)
        if not target.is_file():
            raise StorageError(f"对象不存在：{key}")
        yield target  # no copy needed on local disk


class S3Storage(ObjectStorage):
    name = "s3"

    def __init__(self) -> None:
        try:
            import boto3
            from botocore.config import Config
            from botocore.exceptions import ClientError
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise StorageError("ASSETHUB_STORAGE_BACKEND=s3 需要先安装 boto3") from exc
        self._client_error = ClientError
        self.bucket = config.S3_BUCKET
        self.client = boto3.client(
            "s3",
            endpoint_url=config.S3_ENDPOINT or None,
            region_name=config.S3_REGION,
            aws_access_key_id=config.S3_ACCESS_KEY or None,
            aws_secret_access_key=config.S3_SECRET_KEY or None,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def _missing(self, exc: Exception) -> bool:
        code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
        return code in {"404", "NoSuchKey", "NotFound"}

    def _get(self, key: str, **extra: Any) -> Any:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=check_key(key), **extra)["Body"]
        except self._client_error as exc:
            if self._missing(exc):
                raise StorageError(f"对象不存在：{key}") from exc
            raise

    def put_file(self, key: str, source: Path, *, content_type: str | None = None, move: bool = False) -> int:
        size = source.stat().st_size
        extra = {"ContentType": content_type} if content_type else None
        self.client.upload_file(str(source), self.bucket, check_key(key), ExtraArgs=extra)
        if move:
            source.unlink(missing_ok=True)
        return size

    def open(self, key: str) -> BinaryIO:
        return self._get(key)

    def _head(self, key: str) -> dict | None:
        try:
            return self.client.head_object(Bucket=self.bucket, Key=check_key(key))
        except self._client_error as exc:
            if self._missing(exc):
                return None
            raise

    def exists(self, key: str) -> bool:
        return self._head(key) is not None

    def size(self, key: str) -> int:
        head = self._head(key)
        if head is None:
            raise StorageError(f"对象不存在：{key}")
        return int(head["ContentLength"])

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=check_key(key))

    def iter_range(self, key: str, start: int = 0, end: int | None = None, block: int = _BLOCK) -> Iterator[bytes]:
        span = f"bytes={start}-{'' if end is None else end}"
        with closing(self._get(key, Range=span)) as stream:
            yield from _read_blocks(stream, None, block)


@lru_cache(maxsize=1)
def get_storage() -> ObjectStorage:
    if config.STORAGE_BACKEND == "local":
        return LocalStorage(config.OBJECT_DIR)
    if config.STORAGE_BACKEND == "s3":
        return S3Storage()
    raise StorageError("ASSETHUB_STORAGE_BACKEND 只支持 local 或 s3")
