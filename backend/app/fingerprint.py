"""M4 perceptual fingerprints: pHash (DCT) + dHash (gradient) and multi-index hashing.

pHash: 32x32 grayscale -> 2-D DCT -> top-left 8x8 low-frequency block -> compare
with the median (64 bit).  dHash: 9x8 grayscale, horizontal neighbour difference
(64 bit).  Two images count as similar only when *both* Hamming distances are
below their thresholds, which cuts the false positives of either hash alone.

Multi-index hashing (MIH): the 64-bit pHash is split into four 16-bit segments,
each stored in its own indexed column.  If two hashes differ in at most ``r``
bits, the pigeonhole principle says at least one segment differs in at most
``r // 4`` bits.  Querying every value within that radius of each segment
recalls all true neighbours (no misses), and only the candidates need an exact
full-length distance check instead of comparing against the whole library.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from itertools import combinations
from pathlib import Path
from typing import NamedTuple

from PIL import Image, ImageOps

SEGMENTS = 4
SEGMENT_BITS = 16
HASH_BITS = SEGMENTS * SEGMENT_BITS

_DCT_SIZE = 32
_LOW = 8
# 32x32 灰度图里最亮与最暗相差不足这个级数，就当作没有可辨认的内容（纯色、近乎空白）：
# 这类图片的 dHash 恒为 0、pHash 只剩噪声，互相会被误判为相似，所以不生成感知指纹，只做 SHA-256 完全重复判断。
FLAT_RANGE = 8


class Fingerprint(NamedTuple):
    phash: int
    dhash: int

    @property
    def phash_hex(self) -> str:
        return f"{self.phash:016x}"

    @property
    def dhash_hex(self) -> str:
        return f"{self.dhash:016x}"

    @property
    def segments(self) -> tuple[int, int, int, int]:
        return split_segments(self.phash)


# cos((2x+1) * u * pi / 2N) for the first 8 frequencies; computed once.
_COS = [
    [math.cos((2 * x + 1) * u * math.pi / (2 * _DCT_SIZE)) for x in range(_DCT_SIZE)]
    for u in range(_LOW)
]


def _gray_image(path: Path) -> Image.Image:
    """Decode once: apply EXIF orientation, put transparency on white, convert to grayscale."""
    with Image.open(path) as source:
        source.load()
        image = ImageOps.exif_transpose(source)
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            image = Image.alpha_composite(background, rgba)
        return ImageOps.grayscale(image)


def phash_from_pixels(pixels: list[int]) -> int:
    """``pixels`` is a row-major 32x32 grayscale image."""
    n = _DCT_SIZE
    # first pass: DCT along rows' x axis for the 8 low frequencies -> tmp[u][y]
    tmp = [[0.0] * n for _ in range(_LOW)]
    for u in range(_LOW):
        cu = _COS[u]
        row = tmp[u]
        for y in range(n):
            total = 0.0
            for x in range(n):
                total += cu[x] * pixels[x * n + y]
            row[y] = total
    # second pass: along y -> coefficient[u][v]
    coeffs: list[float] = []
    for u in range(_LOW):
        for v in range(_LOW):
            cv = _COS[v]
            coeffs.append(sum(tmp[u][y] * cv[y] for y in range(n)))
    ordered = sorted(coeffs)
    median = (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
    bits = 0
    for index, value in enumerate(coeffs):
        if value > median:
            bits |= 1 << (HASH_BITS - 1 - index)
    return bits


def dhash_from_pixels(pixels: list[int]) -> int:
    """``pixels`` is a row-major 9 (wide) x 8 (high) grayscale image."""
    bits = 0
    index = 0
    for y in range(8):
        for x in range(8):
            if pixels[y * 9 + x] > pixels[y * 9 + x + 1]:
                bits |= 1 << (HASH_BITS - 1 - index)
            index += 1
    return bits


def compute(path: Path) -> Fingerprint | None:
    """Fingerprint an image file; ``None`` when it cannot be decoded or has no visible structure."""
    try:
        gray = _gray_image(path)
        # 灰度图每个像素一个字节，tobytes() 就是按行展开的像素值（Image.getdata 在 Pillow 14 移除）。
        square = list(gray.resize((_DCT_SIZE, _DCT_SIZE), Image.Resampling.LANCZOS).tobytes())
        if max(square) - min(square) < FLAT_RANGE:
            return None
        wide = list(gray.resize((9, 8), Image.Resampling.LANCZOS).tobytes())
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    return Fingerprint(phash_from_pixels(square), dhash_from_pixels(wide))


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def parse_hex(value: str) -> int:
    return int(value, 16)


# ---------------------------------------------------------------- multi-index hashing


def split_segments(value: int) -> tuple[int, int, int, int]:
    mask = (1 << SEGMENT_BITS) - 1
    return tuple((value >> (SEGMENT_BITS * (SEGMENTS - 1 - i))) & mask for i in range(SEGMENTS))  # type: ignore[return-value]


def segment_radius(radius: int) -> int:
    """Pigeonhole bound: distance <= radius  =>  some segment differs in <= radius // 4 bits."""
    return radius // SEGMENTS


def neighbours(segment: int, radius: int) -> Iterator[int]:
    """All 16-bit values within ``radius`` bits of ``segment`` (itself included)."""
    for flips in range(radius + 1):
        for positions in combinations(range(SEGMENT_BITS), flips):
            value = segment
            for pos in positions:
                value ^= 1 << pos
            yield value


def candidate_values(phash: int, radius: int) -> list[list[int]]:
    """Per-segment lookup values for a query hash (137 each when radius=10)."""
    k = segment_radius(radius)
    return [sorted(set(neighbours(seg, k))) for seg in split_segments(phash)]
