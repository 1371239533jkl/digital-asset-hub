"""Archive unpacking, thumbnails and demo media generation.

ZIP/TAR/GZ use the standard library. RAR/7Z are supported when the optional
`rarfile` / `py7zr` packages are installed; otherwise the archive is still
accepted and downloadable, just without extracted children.
"""

import io
import os
import re
import shutil
import subprocess
import tarfile
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import config
from .errors import bad_request, too_large, unavailable

IMAGE_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}
DOC_MIME = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".html": "text/html",
    ".htm": "text/html",
}
ARCHIVE_MIME = {
    "application/zip": "application/zip",
    "application/x-zip-compressed": "application/zip",
    "application/vnd.rar": "application/vnd.rar",
    "application/x-rar-compressed": "application/vnd.rar",
    "application/x-rar": "application/vnd.rar",
    "application/x-7z-compressed": "application/x-7z-compressed",
    "application/x-tar": "application/x-tar",
    "application/gzip": "application/gzip",
    "application/x-gzip": "application/gzip",
    "application/x-compressed-tar": "application/x-tar",
}

IMAGE_EXT = tuple(IMAGE_MIME)
VIDEO_EXT = tuple(VIDEO_MIME)
MEDIA_EXT = IMAGE_EXT + VIDEO_EXT


class ArchiveUnsupported(Exception):
    """Raised when the installed Python packages cannot open this archive type."""


@dataclass
class MediaFile:
    filename: str
    mime_type: str
    asset_type: str
    size: int
    path: Path


def media_info(filename: str) -> tuple[str, str] | None:
    suffix = Path(filename).suffix.lower()
    if suffix in IMAGE_MIME:
        return "IMAGE", IMAGE_MIME[suffix]
    if suffix in VIDEO_MIME:
        return "VIDEO", VIDEO_MIME[suffix]
    return None


def normalize_mime(mime: str, asset_type: str) -> str:
    value = (mime or "").strip().lower()
    if asset_type == "ARCHIVE":
        return ARCHIVE_MIME.get(value, value)
    return value


def archive_mime_from_name(filename: str) -> str:
    name = filename.lower()
    if name.endswith((".tar.gz", ".tgz")):
        return "application/gzip"
    suffix = Path(name).suffix
    return {
        ".zip": "application/zip",
        ".rar": "application/vnd.rar",
        ".7z": "application/x-7z-compressed",
        ".tar": "application/x-tar",
        ".gz": "application/gzip",
    }.get(suffix, "application/zip")


def archive_kind(mime: str, filename: str) -> str:
    value = normalize_mime(mime, "ARCHIVE")
    name = filename.lower()
    if value == "application/zip":
        return "zip"
    if value == "application/vnd.rar":
        return "rar"
    if value == "application/x-7z-compressed":
        return "7z"
    if value == "application/x-tar":
        return "tar"
    if value == "application/gzip":
        return "tar" if name.endswith((".tar.gz", ".tgz")) else "gz"
    return "unknown"


def _safe_name(name: str) -> str:
    normalized = name.replace("\\", "/")
    base = Path(normalized).name
    base = re.sub(r"[\x00-\x1f]", "", base).strip()
    return base


def _cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def extract_media(
    source: Path,
    mime: str,
    filename: str,
    *,
    media_filter: set[str] | None = None,
) -> list[MediaFile]:
    """Extract supported image/video entries. Returns paths inside a temp dir."""
    if not source.exists():
        raise unavailable("存储文件不存在，请重新上传")
    kind = archive_kind(mime, filename)
    outdir = config.TMP_DIR / f"extract-{uuid.uuid4().hex}"
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        if kind == "zip":
            result = _extract_zip(source, outdir)
        elif kind == "tar":
            result = _extract_tar(source, outdir)
        elif kind == "gz":
            result = _extract_gz(source, outdir, filename)
        elif kind == "7z":
            result = _extract_7z(source, outdir)
        elif kind == "rar":
            result = _extract_rar(source, outdir)
        else:
            raise ArchiveUnsupported(filename)
    except Exception:
        _cleanup(outdir)
        raise

    if media_filter is not None:
        result = [item for item in result if item.asset_type in media_filter]
    if len(result) > config.MAX_ARCHIVE_MEDIA:
        _cleanup(outdir)
        raise too_large(f"压缩包内媒体文件超过 {config.MAX_ARCHIVE_MEDIA} 个")
    return result


def _check_entries(count: int) -> None:
    if count > config.MAX_ARCHIVE_ENTRIES:
        raise too_large(f"压缩包内条目超过 {config.MAX_ARCHIVE_ENTRIES} 个")


def _extract_zip(source: Path, outdir: Path) -> list[MediaFile]:
    result: list[MediaFile] = []
    total = 0
    try:
        with zipfile.ZipFile(source) as zf:
            infos = zf.infolist()
            _check_entries(len(infos))
            for info in infos:
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if name.startswith("__MACOSX/") or "/." in name or Path(name).name.startswith("."):
                    continue
                parts = Path(name).parts
                if name.startswith("/") or ".." in parts:
                    raise bad_request("压缩包内包含非法路径")
                if info.flag_bits & 0x1:
                    raise bad_request("压缩包已加密，暂不支持")
                total += info.file_size
                if total > config.MAX_ARCHIVE_BYTES:
                    raise too_large("压缩包解压后超过允许大小")
                media = media_info(name)
                if media is None:
                    continue
                asset_type, mime = media
                target = outdir / f"{len(result):03d}-{_safe_name(name)}"
                with zf.open(info) as reader, open(target, "wb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                result.append(_media_item(target, _safe_name(name), asset_type, mime))
    except zipfile.BadZipFile as exc:
        raise bad_request("压缩包损坏或格式不正确") from exc
    return result


def _extract_tar(source: Path, outdir: Path) -> list[MediaFile]:
    result: list[MediaFile] = []
    total = 0
    try:
        with tarfile.open(source, "r:*") as tf:
            members = tf.getmembers()
            _check_entries(len(members))
            for member in members:
                if not member.isfile():
                    if member.issym() or member.islnk():
                        raise bad_request("压缩包内不允许使用链接")
                    continue
                name = member.name.replace("\\", "/")
                if name.startswith("__MACOSX/") or Path(name).name.startswith("."):
                    continue
                if name.startswith("/") or ".." in Path(name).parts:
                    raise bad_request("压缩包内包含非法路径")
                total += member.size
                if total > config.MAX_ARCHIVE_BYTES:
                    raise too_large("压缩包解压后超过允许大小")
                media = media_info(name)
                if media is None:
                    continue
                asset_type, mime = media
                reader = tf.extractfile(member)
                if reader is None:
                    continue
                target = outdir / f"{len(result):03d}-{_safe_name(name)}"
                with reader, open(target, "wb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                result.append(_media_item(target, _safe_name(name), asset_type, mime))
    except tarfile.TarError as exc:
        raise bad_request("压缩包损坏或格式不正确") from exc
    return result


def _extract_gz(source: Path, outdir: Path, filename: str) -> list[MediaFile]:
    import gzip

    inner_name = Path(filename).name
    if inner_name.lower().endswith(".gz"):
        inner_name = inner_name[:-3]
    media = media_info(inner_name)
    if media is None:
        return []
    try:
        with gzip.open(source, "rb") as reader:
            data = reader.read(config.MAX_ARCHIVE_BYTES + 1)
    except OSError as exc:
        raise bad_request("压缩包损坏或格式不正确") from exc
    if len(data) > config.MAX_ARCHIVE_BYTES:
        raise too_large("压缩包解压后超过允许大小")
    asset_type, mime = media
    target = outdir / f"000-{_safe_name(inner_name)}"
    target.write_bytes(data)
    return [_media_item(target, _safe_name(inner_name), asset_type, mime)]


def _extract_7z(source: Path, outdir: Path) -> list[MediaFile]:
    try:
        import py7zr  # type: ignore
    except ImportError as exc:
        raise ArchiveUnsupported("7z") from exc
    result: list[MediaFile] = []
    try:
        with py7zr.SevenZipFile(source, mode="r") as archive:
            if archive.needs_password():
                raise bad_request("压缩包已加密，暂不支持")
            names = archive.getnames()
            _check_entries(len(names))
            media_names = [name for name in names if media_info(_safe_name(name))]
            if not media_names:
                return []
            archive.extract(path=outdir, targets=media_names)
    except ArchiveUnsupported:
        raise
    except Exception as exc:
        raise bad_request("压缩包损坏或格式不正确") from exc
    for index, name in enumerate(media_names):
        target = outdir / name
        if not target.exists():
            matches = list(outdir.rglob(_safe_name(name)))
            if not matches:
                continue
            target = matches[0]
        asset_type, mime = media_info(_safe_name(name))  # type: ignore[misc]
        result.append(_media_item(target, _safe_name(name), asset_type, mime))
    return result


def _extract_rar(source: Path, outdir: Path) -> list[MediaFile]:
    try:
        import rarfile  # type: ignore
    except ImportError as exc:
        raise ArchiveUnsupported("rar") from exc
    result: list[MediaFile] = []
    try:
        with rarfile.RarFile(source) as archive:
            if archive.needs_password():
                raise bad_request("压缩包已加密，暂不支持")
            infos = archive.infolist()
            _check_entries(len(infos))
            for info in infos:
                if info.isdir():
                    continue
                name = info.filename
                media = media_info(_safe_name(name))
                if media is None:
                    continue
                target = outdir / f"{len(result):03d}-{_safe_name(name)}"
                with archive.open(info) as reader, open(target, "wb") as writer:
                    shutil.copyfileobj(reader, writer)
                asset_type, mime = media
                result.append(_media_item(target, _safe_name(name), asset_type, mime))
    except rarfile.RarCannotExec as exc:
        raise ArchiveUnsupported("rar") from exc
    except Exception as exc:
        raise bad_request("压缩包损坏或格式不正确") from exc
    return result


def _media_item(path: Path, filename: str, asset_type: str, mime: str) -> MediaFile:
    return MediaFile(
        filename=filename,
        mime_type=mime,
        asset_type=asset_type,
        size=path.stat().st_size,
        path=path,
    )


# ---------------- thumbnails ----------------

def _font(size: int):
    for candidate in (
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ):
        if os.path.exists(candidate):
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def placeholder_jpeg(label: str, width: int = 800, height: int = 600) -> bytes:
    image = Image.new("RGB", (width, height), (43, 34, 38))
    draw = ImageDraw.Draw(image)
    font = _font(max(18, width // 18))
    font_size = getattr(font, "size", max(18, width // 18))
    lines = [label[i : i + 24] for i in range(0, min(len(label), 72), 24)]
    y = height // 2 - (len(lines) - 1) * (font_size + 10) // 2
    for line in lines:
        try:
            box = draw.textbbox((0, 0), line, font=font)
            draw.text(((width - (box[2] - box[0])) / 2, y), line, fill=(255, 255, 255), font=font)
        except (AttributeError, TypeError):
            draw.text((20, y), line, fill=(255, 255, 255))
        y += font_size + 10
    return _jpeg_bytes(image)


def _jpeg_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


def image_thumbnail(path: Path, width: int) -> bytes:
    with Image.open(path) as image:
        image.thumbnail((width, width))
        return _jpeg_bytes(image)


def ffmpeg_executable() -> str | None:
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, OSError):
        return None


def video_thumbnail(path: Path, width: int) -> bytes | None:
    executable = ffmpeg_executable()
    if not executable:
        return None
    try:
        completed = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-ss",
                "0.2",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                f"scale={width}:-2",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ],
            capture_output=True,
            check=False,
            timeout=45,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not completed.stdout:
        return None
    return completed.stdout


def thumbnail_bytes(path: Path, mime: str, width: int, label: str) -> bytes:
    try:
        if mime.startswith("image/"):
            return image_thumbnail(path, width)
        if mime.startswith("video/"):
            data = video_thumbnail(path, width)
            if data:
                return data
    except OSError:
        pass
    return placeholder_jpeg(label, width=width, height=max(width, 600))


# ---------------- demo media generation ----------------

def generate_demo_jpeg(path: Path, label: str, width: int = 1200, height: int = 800) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (width, height), (43, 34, 38))
    draw = ImageDraw.Draw(image)
    for offset in range(0, width, 80):
        draw.line([(offset, 0), (offset, height)], fill=(54, 42, 48), width=1)
    font = _font(54)
    title = label if len(label) <= 18 else label[:18] + "…"
    try:
        box = draw.textbbox((0, 0), title, font=font)
        draw.text(((width - (box[2] - box[0])) / 2, height / 2 - 30), title, fill=(255, 255, 255), font=font)
    except (AttributeError, TypeError):
        draw.text((40, height / 2 - 30), title, fill=(255, 255, 255), font=font)
    path.write_bytes(_jpeg_bytes(image))


def generate_demo_video(path: Path, seconds: int = 2) -> bool:
    executable = ffmpeg_executable()
    if not executable:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    commands = [
        ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"],
        ["-c:v", "mpeg4", "-pix_fmt", "yuv420p"],
    ]
    for codec in commands:
        completed = subprocess.run(
            [
                executable,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size=1280x720:rate=25:duration={seconds}",
                *codec,
                str(path),
            ],
            capture_output=True,
            check=False,
            timeout=90,
        )
        if completed.returncode == 0 and path.exists() and path.stat().st_size > 0:
            return True
    return False


def make_demo_zip(path: Path, entries: list[tuple[str, Path]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, source in entries:
            zf.write(source, arcname=arcname)
