"""Local indexing helpers for perceptual duplicate and content checks."""

import io
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

from PIL import Image, ImageOps

from . import config
from .timeutil import now_str


def _normalize(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[\u200b-\u200f\ufeff]", "", text)
    text = re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)
    return text


def perceptual_hash(path: Path) -> str | None:
    try:
        with Image.open(path) as source:
            image = ImageOps.grayscale(source).resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(image.getdata())
        bits = [pixels[y * 9 + x] > pixels[y * 9 + x + 1] for y in range(8) for x in range(8)]
        return f"{sum((1 << bit) for bit, value in enumerate(bits) if value):016x}"
    except (OSError, ValueError):
        return None


def _document_text(path: Path, mime_type: str) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".json", ".xml", ".html"}:
        try:
            return path.read_text(encoding="utf-8", errors="ignore")[:200_000]
        except OSError:
            return ""
    if suffix == ".docx":
        try:
            with zipfile.ZipFile(path) as archive:
                from xml.etree import ElementTree
                root = ElementTree.fromstring(archive.read("word/document.xml"))
            return " ".join(node.text or "" for node in root.iter() if node.tag.endswith("}t"))[:200_000]
        except (OSError, KeyError, zipfile.BadZipFile, ValueError):
            return ""
    if mime_type.startswith("image/"):
        engine = shutil.which("tesseract")
        if engine:
            try:
                result = subprocess.run([engine, str(path), "stdout", "-l", "chi_sim+eng"], capture_output=True, timeout=20, check=False)
                if result.returncode == 0:
                    return result.stdout.decode("utf-8", errors="ignore")[:100_000]
            except (OSError, subprocess.TimeoutExpired):
                pass
    return ""


def index_asset(conn, asset: dict, *, force: bool = False) -> dict:
    cached = conn.execute("SELECT * FROM asset_intelligence WHERE asset_id = ?", (asset["asset_id"],)).fetchone()
    if cached and not force:
        return dict(cached)
    path = (config.DATA_DIR / asset["file_path"]).resolve() if asset.get("file_path") else None
    if path is None or not path.is_file():
        extracted = ""
        image_hash = None
    else:
        extracted = _document_text(path, asset.get("mime_type") or "")
        image_hash = perceptual_hash(path) if asset.get("asset_type") == "IMAGE" else None
    terms = conn.execute("SELECT term, severity FROM forbidden_terms WHERE enabled = 1").fetchall()
    normalized = _normalize(f"{asset.get('name', '')} {asset.get('original_filename', '')} {extracted}")
    hits = []
    score = 0
    for row in terms:
        term = str(row["term"])
        norm_term = _normalize(term)
        if norm_term and norm_term in normalized:
            hits.append({"term": term, "severity": int(row["severity"])})
            score += int(row["severity"])
    score = min(score, 100)
    conn.execute(
        "INSERT OR REPLACE INTO asset_intelligence (asset_id, perceptual_hash, extracted_text, compliance_score, compliance_hits, indexed_at) VALUES (?, ?, ?, ?, ?, ?)",
        (asset["asset_id"], image_hash, extracted, score, json.dumps(hits, ensure_ascii=False), now_str()),
    )
    return {"asset_id": asset["asset_id"], "perceptual_hash": image_hash, "extracted_text": extracted, "compliance_score": score, "compliance_hits": json.dumps(hits, ensure_ascii=False), "indexed_at": now_str()}


def hamming_distance(left: str, right: str) -> int:
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except ValueError:
        return 64


def intelligence_payload(row: dict) -> dict:
    try:
        hits = json.loads(row.get("compliance_hits") or "[]")
    except json.JSONDecodeError:
        hits = []
    return {
        "perceptualHash": row.get("perceptual_hash"),
        "extractedText": row.get("extracted_text") or "",
        "complianceScore": row.get("compliance_score", 0),
        "complianceHits": hits,
        "indexedAt": row.get("indexed_at"),
        "ocrAvailable": bool(shutil.which("tesseract")),
    }
