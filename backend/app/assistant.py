"""M9 AI 助手业务逻辑：一句话找素材 + 文案生成。

两个功能各自有降级路径：
- 一句话找素材：模型失败时本地分词 → M5 keyword_search。
- 文案生成：模型失败时返回模板文案。
两个功能的结果都需要过 M6 合规检测（生成文案）或 M5 检索（找素材）。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from . import compliance, search
from .db import DbConnection
from .llm import gateway, redact
from .timeutil import now_str

logger = logging.getLogger("assethub.assistant")

# ---------------------------------------------------------------- 本地词典

_SYNONYM: dict[str, str] = {
    "图片": "IMAGE", "照片": "IMAGE", "视频": "VIDEO", "短视频": "VIDEO",
    "文档": "DOCUMENT", "文件": "DOCUMENT", "压缩包": "ARCHIVE",
}

_SYSTEM_FIND = """你是企业素材管理系统的搜索助手。用户输入一句话描述他想找的素材，
你把它转换成 JSON 格式的结构化条件（严格 JSON，不要 markdown 代码块），字段：
{
  "keywords": ["关键词1", "关键词2"],   // 最多5个
  "assetType": "IMAGE|VIDEO|DOCUMENT|ARCHIVE|null",
  "tags": ["标签1"],                    // 最多3个，可为空数组
  "category": "分类编码或null"
}
只输出 JSON，不要解释。"""

_SYSTEM_COPY = """你是企业素材管理系统的文案生成助手。根据提供的素材信息，
为员工生成朋友圈/社交媒体分享文案，语气{tone}，字数约{length}字。
只输出文案正文，不要标题和解释。"""


# ---------------------------------------------------------------- 一句话找素材

def _local_parse(query: str) -> dict[str, Any]:
    """本地规则解析：分词 + 同义词表 → 结构化条件（降级路径）。"""
    asset_type = None
    for kw, atype in _SYNONYM.items():
        if kw in query:
            asset_type = atype
            query = query.replace(kw, "")
    keywords = list(dict.fromkeys(w for w in re.findall(r"[一-鿿]{2,}|[A-Za-z0-9]{2,}", query) if w))[:5]
    return {"keywords": keywords, "assetType": asset_type, "tags": [], "category": None}


def _llm_parse(conn: DbConnection, user: dict, query: str) -> tuple[dict[str, Any], bool]:
    """用模型解析；失败时返回 (local_result, fallback=True)。"""
    # 脱敏
    masked, mapping = redact.redact(query)
    result = gateway.chat(
        conn, user["user_id"],
        feature="asset_search",
        messages=[
            {"role": "system", "content": _SYSTEM_FIND},
            {"role": "user", "content": masked},
        ],
        temperature=0.1,
        masked_count=len(mapping),
    )
    if result.fallback or not result.content:
        return _local_parse(query), True
    try:
        parsed = json.loads(result.content.strip())
        # 还原（通常不会有还原，但保险起见）
        kw_restored = [redact.restore(k, mapping) for k in (parsed.get("keywords") or [])]
        return {
            "keywords": kw_restored[:5],
            "assetType": parsed.get("assetType"),
            "tags": (parsed.get("tags") or [])[:3],
            "category": parsed.get("category"),
        }, False
    except (json.JSONDecodeError, TypeError):
        logger.warning("llm_parse json decode failed: %s", result.content[:200])
        return _local_parse(query), True


def find_assets(
    conn: DbConnection, user: dict, query: str, *, page: int = 1, page_size: int = 20
) -> dict[str, Any]:
    """一句话找素材：解析 → M5 检索 → 返回结果。"""
    parsed, fallback = _llm_parse(conn, user, query)
    keywords = " ".join(parsed.get("keywords") or [query])
    asset_type = parsed.get("assetType")
    category = parsed.get("category")
    result = search.keyword_search(
        conn, user,
        query=keywords,
        page=page, page_size=page_size,
        asset_type=asset_type if asset_type in ("IMAGE", "VIDEO", "DOCUMENT", "ARCHIVE") else None,
        category_code=category,
    )
    return {
        "query": query,
        "parsed": parsed,
        "fallback": fallback,
        **result,
    }


# ---------------------------------------------------------------- 文案生成

_TONE_MAP = {"default": "活泼自然", "formal": "专业正式", "casual": "轻松口语", "promotion": "促销吸引"}


def _template_copy(asset_name: str, tags: list[str]) -> str:
    tag_str = "、".join(tags[:3]) if tags else ""
    suffix = f"（{tag_str}）" if tag_str else ""
    return f"【新品上市】{asset_name}{suffix}，欢迎关注！"


def _build_asset_context(asset: dict, tags: list[str]) -> str:
    parts = [f"素材名：{asset['name']}"]
    if asset.get("description"):
        parts.append(f"简介：{asset['description']}")
    if tags:
        parts.append(f"标签：{'、'.join(tags)}")
    # OCR 文本（若有）
    return "\n".join(parts)


def generate_copy(
    conn: DbConnection, user: dict, asset_id: str, *,
    tone: str = "default", length: int = 100,
) -> dict[str, Any]:
    """文案生成：基于素材信息调用模型，结果过 M6 合规检测后返回。"""
    from . import assets as _assets
    row = conn.one("SELECT * FROM assets WHERE asset_id = ? AND deleted_at IS NULL", (asset_id,))
    if row is None:
        from .errors import not_found
        raise not_found("素材不存在", "ASSET_NOT_FOUND")
    asset = dict(row)
    tags = _assets.load_tags(conn, [asset_id]).get(asset_id, [])
    context_text = _build_asset_context(asset, tags)

    tone_desc = _TONE_MAP.get(tone, _TONE_MAP["default"])
    system_prompt = _SYSTEM_COPY.format(tone=tone_desc, length=length)

    masked, mapping = redact.redact(context_text)
    masked_count = len(mapping)

    result = gateway.chat(
        conn, user["user_id"],
        feature="copy_generation",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"素材信息：\n{masked}"},
        ],
        temperature=0.7,
        masked_count=masked_count,
    )
    if result.fallback or not result.content:
        copy_text = _template_copy(asset["name"], tags)
        fallback = True
    else:
        copy_text = redact.restore(result.content.strip(), mapping)
        fallback = False

    # M6 合规检测
    ac, patterns = compliance._load_ac(conn)
    hits = compliance.scan_fields({"CONTENT": copy_text}, ac, patterns)
    risk_score = compliance.compute_score(hits)

    return {
        "assetId": asset_id,
        "assetName": asset["name"],
        "copy": copy_text,
        "tone": tone,
        "fallback": fallback,
        "complianceScore": risk_score,
        "complianceLevel": compliance._risk_level(risk_score),
        "complianceHits": len(hits),
        "createdAt": now_str(),
    }


# ---------------------------------------------------------------- LLM 用量查询

def usage_summary(conn: DbConnection, *, by: str = "day", page: int = 1, page_size: int = 30) -> dict[str, Any]:
    """按日/按人统计 LLM 用量（管理端）。"""
    if by == "user":
        rows = conn.all(
            """
            SELECT user_id, feature, COUNT(*) AS calls,
                   SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
                   SUM(fallback) AS fallback_count
            FROM llm_usage
            GROUP BY user_id, feature
            ORDER BY calls DESC
            LIMIT ? OFFSET ?
            """,
            (page_size, (page - 1) * page_size),
        )
        total = int(conn.scalar("SELECT COUNT(DISTINCT user_id) FROM llm_usage") or 0)
    else:  # day
        rows = conn.all(
            """
            SELECT DATE(created_at) AS day, feature, COUNT(*) AS calls,
                   SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
                   SUM(fallback) AS fallback_count
            FROM llm_usage
            GROUP BY day, feature
            ORDER BY day DESC
            LIMIT ? OFFSET ?
            """,
            (page_size, (page - 1) * page_size),
        )
        total = int(conn.scalar("SELECT COUNT(DISTINCT DATE(created_at)) FROM llm_usage") or 0)
    return {
        "by": by,
        "total": total,
        "page": page,
        "pageSize": page_size,
        "items": [dict(r) for r in rows],
    }
