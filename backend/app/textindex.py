"""M5 文本处理：折叠归一化、分词（中文字符二元组 + 英文单词）、切片与高亮片段。

全部是纯函数，不碰数据库。归一化只做 NFKC 折叠 + 小写，供分词与命中定位使用。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from . import config

MAX_TERM_LEN = 32  # index_terms.term 列宽（字节）

# CJK 连续段按相邻两字切二元组；孤立单字保留为单元词。
_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿぀-ㇿ가-힯]+")
_WORD = re.compile(r"[a-z0-9]+(?:[._'-][a-z0-9]+)*")
_SENTENCE_END = "。！？；.!?;\n"


@dataclass(frozen=True)
class Chunk:
    seq: int
    content: str
    start: int  # 在该字段原文中的字符区间
    end: int


def normalize(text: str) -> str:
    """全角→半角、转小写（NFKC 一次完成）；只用于分词与命中定位。"""
    return unicodedata.normalize("NFKC", text).lower()


def tokenize(text: str) -> list[str]:
    """词条序列（保留重复，供统计词频）。中文二元组，英文/数字小写整词。"""
    folded = normalize(text)
    terms: list[str] = []
    pos = 0
    for match in _CJK.finditer(folded):
        terms.extend(_words(folded[pos : match.start()]))
        run = match.group()
        if len(run) == 1:
            terms.append(run)
        else:
            terms.extend(run[i : i + 2] for i in range(len(run) - 1))
        pos = match.end()
    terms.extend(_words(folded[pos:]))
    return terms


def _words(segment: str) -> list[str]:
    return [w[:MAX_TERM_LEN] for w in _WORD.findall(segment)]


def term_freq(text: str) -> Counter[str]:
    return Counter(tokenize(text))


def query_terms(query: str) -> list[str]:
    """查询词条：去重、保持出现顺序。"""
    return list(dict.fromkeys(tokenize(query)))


def split_chunks(text: str, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """按段落合并成每片不超过 ``size`` 字的切片，相邻切片重叠 ``overlap`` 字。

    ``start`` / ``end`` 是切片内容（去掉首尾空白后）在 ``text`` 里的字符区间。
    """
    size = size or config.INDEX_CHUNK_CHARS
    overlap = config.INDEX_CHUNK_OVERLAP if overlap is None else overlap
    if size <= overlap:
        raise ValueError("切片长度必须大于重叠长度")
    pieces = _units(text, size)
    chunks: list[Chunk] = []
    index = 0
    while index < len(pieces):
        first_start = pieces[index][0]
        end = first_start
        while index < len(pieces) and pieces[index][1] - first_start <= size:
            end = pieces[index][1]
            index += 1
        start = first_start - overlap if chunks else first_start
        if chunks:
            start = max(start, chunks[-1].start + 1)  # 切片必须向前推进
        chunk = _trim(text, len(chunks), start, end)
        if chunk.content:
            chunks.append(chunk)
    return chunks


def _trim(text: str, seq: int, start: int, end: int) -> Chunk:
    raw = text[start:end]
    lead = len(raw) - len(raw.lstrip())
    tail = len(raw) - len(raw.rstrip())
    content = raw[lead : len(raw) - tail if tail else len(raw)]
    return Chunk(seq, content, start + lead, end - tail)


def _units(text: str, size: int) -> list[tuple[int, int]]:
    """正文切成不超过 ``size`` 的最小单元：段落 → 句读 → 硬切。"""
    units: list[tuple[int, int]] = []
    for para in re.finditer(r"[^\n]+", text):
        start, end = para.start(), para.end()
        if end - start <= size:
            units.append((start, end))
            continue
        cursor = start
        for pos in range(start, end):
            if text[pos] in _SENTENCE_END:
                units.extend(_hard_cut(cursor, pos + 1, size))
                cursor = pos + 1
        if cursor < end:
            units.extend(_hard_cut(cursor, end, size))
    return [(s, e) for s, e in units if text[s:e].strip()]


def _hard_cut(start: int, end: int, size: int) -> list[tuple[int, int]]:
    return [(pos, min(pos + size, end)) for pos in range(start, end, size)]


def snippet(content: str, terms: list[str], width: int = 120) -> str:
    """取首个命中附近的片段，命中词用【】标出；没有命中时取开头。"""
    folded = normalize(content)
    if len(folded) != len(content):  # NFKC 改变了长度，无法定位
        return content[:width]
    hit, hit_len = -1, 0
    for term in terms:
        pos = folded.find(term)
        if pos >= 0 and (hit < 0 or pos < hit):
            hit, hit_len = pos, len(term)
    if hit < 0:
        return content[:width]
    start = max(hit - width // 3, 0)
    end = min(start + width, len(content))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    left, right = hit - start, hit - start + hit_len
    part = content[start:end]
    return f"{prefix}{part[:left]}【{part[left:right]}】{part[right:]}{suffix}"
