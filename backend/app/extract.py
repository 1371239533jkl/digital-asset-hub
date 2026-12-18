"""M5 正文提取：文档（TXT/MD/CSV/HTML/DOCX/PPTX/PDF）与图片 OCR。

提取失败抛 ``ExtractError``；OCR 依赖本机 Tesseract（默认 ``chi_sim+eng``），
未安装时 ``ocr_available()`` 为 False、``ocr_image`` 返回空串，索引据此降级为只索引元数据。
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar
from xml.etree import ElementTree as ET

from . import config

MAX_TEXT_CHARS = 2_000_000
MAX_ZIP_ENTRY = 50 * 1024 * 1024


class ExtractError(RuntimeError):
    """正文提取失败（格式损坏、依赖缺失等）。调用方降级为只索引元数据。"""


def ocr_available() -> bool:
    return shutil.which(config.TESSERACT_CMD) is not None


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeError:
            continue
    return data.decode("utf-8", errors="replace")


class _Html(HTMLParser):
    _SKIP: ClassVar[set[str]] = {"script", "style", "head"}
    _BLOCK: ClassVar[set[str]] = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_text(raw: str) -> str:
    parser = _Html()
    parser.feed(raw)
    return "".join(parser.parts)


def _csv_text(raw: str) -> str:
    rows = csv.reader(io.StringIO(raw))
    return "\n".join(" ".join(cell.strip() for cell in row if cell.strip()) for row in rows)


def _zip_xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    """解压并解析文档内部 XML；拒绝 DTD / 实体定义，防 XXE 与实体膨胀攻击。"""
    info = zf.getinfo(name)
    if info.file_size > MAX_ZIP_ENTRY:
        raise ExtractError("文档内部文件过大")
    data = zf.read(name)
    head = data[:4096].lstrip()
    head_upper = head.upper()
    if b"<!DOCTYPE" in head_upper or b"<!ENTITY" in head_upper:
        raise ExtractError("文档包含不允许的 DTD / 实体定义")
    return ET.fromstring(data)


def _docx_text(path: Path) -> str:
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path) as zf:
        root = _zip_xml(zf, "word/document.xml")
    return "\n".join("".join(node.text or "" for node in p.iter(f"{ns}t")) for p in root.iter(f"{ns}p"))


def _pptx_text(path: Path) -> str:
    ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    with zipfile.ZipFile(path) as zf:
        slides = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.findall(r"\d+", n)[0]),
        )
        out: list[str] = []
        for name in slides:
            root = _zip_xml(zf, name)
            for p in root.iter(f"{ns}p"):
                line = "".join(node.text or "" for node in p.iter(f"{ns}t"))
                if line.strip():
                    out.append(line)
    return "\n".join(out)


def _pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # 可选依赖
        raise ExtractError("未安装 pypdf，无法提取 PDF 正文") from exc
    out: list[str] = []
    total = 0
    for page in PdfReader(str(path)).pages:
        text = page.extract_text() or ""
        out.append(text)
        total += len(text)
        if total > MAX_TEXT_CHARS:
            break
    return "\n".join(out)


def extract_document(path: Path, suffix: str) -> str:
    """按扩展名提取文档正文；失败抛 ``ExtractError``。"""
    suffix = suffix.lower()
    try:
        if suffix in (".txt", ".md", ".markdown"):
            text = _decode(path.read_bytes()[: MAX_TEXT_CHARS * 4])
        elif suffix == ".csv":
            text = _csv_text(_decode(path.read_bytes()[: MAX_TEXT_CHARS * 4]))
        elif suffix in (".html", ".htm"):
            text = _html_text(_decode(path.read_bytes()[: MAX_TEXT_CHARS * 4]))
        elif suffix == ".docx":
            text = _docx_text(path)
        elif suffix == ".pptx":
            text = _pptx_text(path)
        elif suffix == ".pdf":
            text = _pdf_text(path)
        else:
            raise ExtractError(f"不支持的文档类型：{suffix}")
    except ExtractError:
        raise
    except Exception as exc:
        raise ExtractError(f"正文提取失败：{type(exc).__name__}") from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t　]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_TEXT_CHARS]


def ocr_image(path: Path, timeout: int = 60) -> str:
    """图片 OCR；未安装 Tesseract 返回空串，进程失败抛 ``ExtractError``。"""
    exe = shutil.which(config.TESSERACT_CMD)
    if exe is None:
        return ""
    try:
        from PIL import Image

        with Image.open(path) as image, tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.png"
            image.convert("RGB").save(source)
            completed = subprocess.run(
                [exe, str(source), "stdout", "-l", config.OCR_LANG],
                capture_output=True,
                check=False,
                timeout=timeout,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExtractError(f"OCR 失败：{type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise ExtractError("OCR 进程返回错误")
    text = completed.stdout.decode("utf-8", errors="replace")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()[:MAX_TEXT_CHARS]
