"""M6 内容合规检测：归一化 + Aho-Corasick 自动机 + 变体库 + 风险评分。

流程：
1. 从 DB 加载启用的违禁词及其已确认变体，构建 AC 自动机（Trie + 失败指针）。
2. 对素材的各字段文本进行归一化，同时保留字符偏移映射。
3. 一次扫描输出所有命中 ``{term, variant, field, start, end, severity}``。
4. 按 ``score = min(100, Σ severity × 字段权重 × 命中衰减)`` 计算风险分。
5. 结果写入 ``compliance_results`` / ``compliance_hits``（先删后建，可重复执行）。

缓存：自动机结果用模块变量缓存；词库修改后调用 ``invalidate_cache()``。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import deque
from dataclasses import dataclass
from typing import Any

from . import assets
from .db import DbConnection
from .timeutil import now_str

logger = logging.getLogger("assethub.compliance")

# ---------------------------------------------------------------- normalization

# 零宽字符、软连字、隐形字符
_ZW = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")

# 形近字 / 数字 → 字母 替换（Leet-speak 与中文常见规避手法）
_LEET: dict[str, str] = {
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "①": "1",
    "②": "2",
    "③": "3",
    "④": "4",
    "⑤": "5",
    "⑥": "6",
    "⑦": "7",
    "⑧": "8",
    "⑨": "9",
    "⓪": "0",
    "！": "!",
}

# 常用繁→简映射（仅收录形近易混的字，不追求全量）
_T2S: dict[str, str] = {
    "賭": "赌", "毒": "毒", "賣": "卖", "買": "买",
    "錢": "钱", "槍": "枪", "藥": "药", "強": "强",
    "類": "类", "體": "体", "國": "国", "機": "机",
    "個": "个", "來": "来", "對": "对", "時": "时",
    "說": "说", "為": "为", "會": "会", "後": "后",
    "還": "还", "從": "从", "與": "与", "長": "长",
}


def normalize(text: str) -> tuple[str, list[int]]:
    """归一化文本，返回 (normalized_text, offsets)。

    ``offsets[i]`` 是 normalized_text[i] 在原始 ``text`` 中的字符偏移，
    用于将自动机命中位置映射回原文。
    """
    # 1. NFKC：全角→半角、组合字符分解（逐字符处理，保证位置可追溯）
    out_chars: list[str] = []
    offsets: list[int] = []
    for orig_pos, orig_ch in enumerate(text):
        norm_ch = unicodedata.normalize("NFKC", orig_ch)
        # 2. 大写→小写
        norm_ch = norm_ch.lower()
        # 3. 繁→简
        norm_ch = "".join(_T2S.get(c, c) for c in norm_ch)
        # 4. Leet 替换
        norm_ch = "".join(_LEET.get(c, c) for c in norm_ch)
        # 5. 零宽/不可见字符 → 跳过（不加入结果，不占位置）
        clean = _ZW.sub("", norm_ch)
        for ch in clean:
            out_chars.append(ch)
            offsets.append(orig_pos)
    return "".join(out_chars), offsets


# ---------------------------------------------------------------- Aho-Corasick

class _AcNode:
    __slots__ = ("children", "fail", "output")

    def __init__(self) -> None:
        self.children: dict[str, _AcNode] = {}
        self.fail: _AcNode | None = None
        # list of (term_id, normalized_pattern, severity)
        self.output: list[tuple[int, str, int]] = []


class AhoCorasick:
    """纯 Python Aho-Corasick 自动机。"""

    def __init__(self) -> None:
        self._root = _AcNode()

    def add(self, term_id: int, pattern: str, severity: int) -> None:
        """插入一个（已归一化的）模式串。"""
        node = self._root
        for ch in pattern:
            node = node.children.setdefault(ch, _AcNode())
        node.output.append((term_id, pattern, severity))

    def build(self) -> None:
        """BFS 构建失败指针；插入所有模式后调用一次。"""
        q: deque[_AcNode] = deque()
        for child in self._root.children.values():
            child.fail = self._root
            q.append(child)
        while q:
            cur = q.popleft()
            for ch, child in cur.children.items():
                fail = cur.fail
                while fail is not None and ch not in fail.children:
                    fail = fail.fail
                child.fail = (fail.children[ch] if fail and ch in fail.children else self._root)
                if child.fail is child:
                    child.fail = self._root
                child.output = child.output + child.fail.output
                q.append(child)

    def search(self, text: str) -> list[tuple[int, str, int, int, int]]:
        """扫描归一化文本，返回 ``(term_id, pattern, severity, start, end)``。

        ``start`` / ``end`` 是在 ``text`` 里的字符区间（左闭右开）。
        """
        results: list[tuple[int, str, int, int, int]] = []
        node = self._root
        for i, ch in enumerate(text):
            while node is not self._root and ch not in node.children:
                node = node.fail  # type: ignore[assignment]
            node = node.children.get(ch, self._root)
            for term_id, pattern, severity in node.output:
                start = i - len(pattern) + 1
                results.append((term_id, pattern, severity, start, i + 1))
        return results


# ---------------------------------------------------------------- cache

_cache_ac: AhoCorasick | None = None
_cache_patterns: dict[int, str] = {}  # term_id → term text (for display)


def invalidate_cache() -> None:
    """词库变更后调用，让下一次检测重新加载词表。"""
    global _cache_ac, _cache_patterns
    _cache_ac = None
    _cache_patterns = {}


def _load_ac(conn: DbConnection) -> tuple[AhoCorasick, dict[int, str]]:
    global _cache_ac, _cache_patterns
    if _cache_ac is not None:
        return _cache_ac, _cache_patterns

    rows = conn.all(
        "SELECT id, term, severity FROM forbidden_terms WHERE enabled = 1"
    )
    patterns: dict[int, str] = {}
    ac = AhoCorasick()
    for row in rows:
        tid = int(row["id"])
        term = str(row["term"])
        severity = int(row["severity"])
        patterns[tid] = term
        norm_term, _ = normalize(term)
        if norm_term:
            ac.add(tid, norm_term, severity)
        # 追加已确认的变体
        variants = conn.all(
            "SELECT variant FROM term_variants WHERE term_id = ? AND status = 'APPROVED'",
            (tid,),
        )
        for vrow in variants:
            norm_v, _ = normalize(str(vrow["variant"]))
            if norm_v and norm_v != norm_term:
                ac.add(tid, norm_v, severity)

    ac.build()
    _cache_ac = ac
    _cache_patterns = patterns
    return ac, patterns


# ---------------------------------------------------------------- field scanning

# 字段权重（与 M5 保持一致思路，合规侧内容字段权重降低）
_FIELD_WEIGHTS: dict[str, float] = {
    "TITLE": 2.0,
    "TAGS": 1.8,
    "DESCRIPTION": 1.2,
    "FILENAME": 1.0,
    "CONTENT": 1.0,
    "OCR": 1.0,
}

# 同一 term_id 的第 k 次命中衰减系数
_DECAY = [1.0, 0.7, 0.4]
_DECAY_DEFAULT = 0.2


@dataclass
class Hit:
    term_id: int
    term: str           # 原始违禁词文本
    matched_text: str   # 命中的原始文本片段
    field: str
    start_offset: int   # 在该字段原文中的偏移
    end_offset: int
    severity: int
    context: str = ""   # 命中前后各 40 字的上下文片段


def _context_snippet(text: str, start: int, end: int, width: int = 40) -> str:
    lo = max(0, start - width)
    hi = min(len(text), end + width)
    return text[lo:hi]


def scan_fields(fields: dict[str, str], ac: AhoCorasick, patterns: dict[int, str]) -> list[Hit]:
    """对各字段文本分别扫描，返回所有 Hit（含原文偏移）。"""
    hits: list[Hit] = []
    for field_name, raw_text in fields.items():
        if not raw_text:
            continue
        norm_text, offsets = normalize(raw_text)
        for term_id, pattern, severity, norm_start, norm_end in ac.search(norm_text):
            # 映射回原文偏移
            orig_start = offsets[norm_start] if norm_start < len(offsets) else norm_start
            orig_end = (offsets[norm_end - 1] + 1) if (norm_end - 1) < len(offsets) else norm_end
            matched_text = raw_text[orig_start:orig_end]
            context = _context_snippet(raw_text, orig_start, orig_end)
            hits.append(Hit(
                term_id=term_id,
                term=patterns.get(term_id, ""),
                matched_text=matched_text,
                field=field_name,
                start_offset=orig_start,
                end_offset=orig_end,
                severity=severity,
                context=context,
            ))
    return hits


def _risk_level(score: int) -> str:
    if score >= 60:
        return "HIGH"
    if score >= 30:
        return "MEDIUM"
    return "LOW"


def compute_score(hits: list[Hit]) -> int:
    """按字段权重与命中衰减累加风险分。"""
    counts: dict[int, int] = {}
    total = 0.0
    for hit in hits:
        w = _FIELD_WEIGHTS.get(hit.field, 1.0)
        k = counts.get(hit.term_id, 0)
        decay = _DECAY[k] if k < len(_DECAY) else _DECAY_DEFAULT
        counts[hit.term_id] = k + 1
        total += hit.severity * w * decay
    return min(100, round(total))


# ---------------------------------------------------------------- DB persistence

def _field_texts(conn: DbConnection, asset: dict) -> dict[str, str]:
    """取素材各字段文本（不走存储层，只用 DB 中已索引的内容）。"""
    asset_id = asset["asset_id"]
    rows = conn.all(
        "SELECT field, content FROM asset_chunks WHERE asset_id = ?",
        (asset_id,),
    )
    # 同一字段可能有多个切片，拼接成完整文本
    field_parts: dict[str, list[str]] = {}
    for row in rows:
        field_parts.setdefault(str(row["field"]), []).append(str(row["content"]))
    # 还需要加上标签（asset_chunks 里没有 TAGS 字段时补充）
    if "TAGS" not in field_parts:
        tag_list = assets.load_tags(conn, [asset_id]).get(asset_id, [])
        if tag_list:
            field_parts["TAGS"] = [" ".join(tag_list)]
    return {f: "\n".join(parts) for f, parts in field_parts.items()}


def save_result(conn: DbConnection, asset_id: str, hits: list[Hit], score: int) -> None:
    """把扫描结果写入 DB（先删后建，幂等）。"""
    conn.execute(
        "DELETE FROM compliance_hits WHERE asset_id = ?", (asset_id,)
    )
    conn.execute(
        "DELETE FROM compliance_results WHERE asset_id = ?", (asset_id,)
    )
    level = _risk_level(score)
    conn.execute(
        """
        INSERT INTO compliance_results (asset_id, score, level, hit_count, review_status, checked_at)
        VALUES (?, ?, ?, ?, 'PENDING', ?)
        """,
        (asset_id, score, level, len(hits), now_str()),
    )
    conn.executemany(
        """
        INSERT INTO compliance_hits
        (asset_id, term_id, variant_id, term, matched_text, field, start_offset, end_offset,
         severity, context, verdict, created_at)
        VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
        """,
        [
            (
                asset_id,
                h.term_id,
                h.term,
                h.matched_text,
                h.field,
                h.start_offset,
                h.end_offset,
                h.severity,
                h.context,
                now_str(),
            )
            for h in hits
        ],
    )
    conn.execute(
        "UPDATE assets SET risk_score = ?, risk_level = ? WHERE asset_id = ?",
        (score, level, asset_id),
    )


def scan_asset(conn: DbConnection, asset: dict) -> dict[str, Any]:
    """扫描一个素材并持久化结果，返回摘要。"""
    ac, patterns = _load_ac(conn)
    if not patterns:
        # 词库为空，快速返回零风险
        save_result(conn, asset["asset_id"], [], 0)
        return {"assetId": asset["asset_id"], "score": 0, "level": "LOW", "hits": 0}
    fields = _field_texts(conn, asset)
    hits = scan_fields(fields, ac, patterns)
    score = compute_score(hits)
    save_result(conn, asset["asset_id"], hits, score)
    return {
        "assetId": asset["asset_id"],
        "score": score,
        "level": _risk_level(score),
        "hits": len(hits),
    }


def step_compliance(conn: DbConnection, asset: dict) -> None:
    """入库后台任务的一步：合规检测。检测失败不阻断其他步骤。"""
    scan_asset(conn, asset)


# ---------------------------------------------------------------- variant generation

def generate_rule_variants(term: str) -> list[str]:
    """基于规则生成变体候选（结果需人工审核后才正式启用）。"""
    variants: set[str] = set()
    # 在每个汉字之间插一个空格
    spaced = " ".join(term)
    if spaced != term:
        variants.add(spaced)
    # 在每个汉字之间插一个星号
    starred = "*".join(term)
    if starred != term:
        variants.add(starred)
    # 在每个汉字之间插一个点
    dotted = "·".join(term)
    if dotted != term:
        variants.add(dotted)
    # 把数字替换为对应汉字数字（逆 Leet）
    _NUM_ZH = {"0": "零", "1": "一", "2": "二", "3": "三",
               "4": "四", "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}
    with_zh_num = "".join(_NUM_ZH.get(c, c) for c in term)
    if with_zh_num != term:
        variants.add(with_zh_num)
    # 大写英文
    upper = term.upper()
    if upper != term:
        variants.add(upper)
    # 返回排序后的候选（排除原词）
    return sorted(v for v in variants if v != term)


# ---------------------------------------------------------------- term CRUD helpers

def load_result(conn: DbConnection, asset_id: str) -> dict[str, Any] | None:
    row = conn.one("SELECT * FROM compliance_results WHERE asset_id = ?", (asset_id,))
    if row is None:
        return None
    hits = conn.all(
        "SELECT * FROM compliance_hits WHERE asset_id = ? ORDER BY field, start_offset",
        (asset_id,),
    )
    return {
        "assetId": asset_id,
        "score": row["score"],
        "level": row["level"],
        "hitCount": row["hit_count"],
        "reviewStatus": row["review_status"],
        "checkedAt": row["checked_at"],
        "hits": [
            {
                "id": h["id"],
                "termId": h["term_id"],
                "term": h["term"],
                "matchedText": h["matched_text"],
                "field": h["field"],
                "startOffset": h["start_offset"],
                "endOffset": h["end_offset"],
                "severity": h["severity"],
                "context": h["context"],
                "verdict": h["verdict"],
                "reviewedBy": h["reviewed_by"],
                "reviewedAt": h["reviewed_at"],
            }
            for h in hits
        ],
    }
