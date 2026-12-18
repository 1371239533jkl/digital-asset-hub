"""M9 模型网关：OpenAI 兼容 /chat/completions，超时、单次重试、熔断降级。

- 未配置 ``LLM_BASE_URL`` 时始终降级（返回 ``None``），业务层走本地规则。
- 连续失败 ``LLM_BREAKER_FAILURES`` 次后熔断 ``LLM_BREAKER_COOLDOWN_SECONDS`` 秒，
  冷却期内请求不再出网，直接降级。
- 用量写 ``llm_usage`` 表：token 数、耗时、是否降级、错误码。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .. import config
from ..db import DbConnection
from ..timeutil import now_str

logger = logging.getLogger("assethub.llm")

BREAKER_OPEN = 0
BREAKER_COOLDOWN_UNTIL = 0.0
_FAILURES = 0


@dataclass
class ChatResult:
    content: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    fallback: bool
    error_code: str | None


def _breaker_tripped() -> bool:
    return BREAKER_COOLDOWN_UNTIL > time.time()


def record_failure() -> None:
    global _FAILURES, BREAKER_COOLDOWN_UNTIL
    _FAILURES += 1
    if _FAILURES >= config.LLM_BREAKER_FAILURES:
        BREAKER_COOLDOWN_UNTIL = time.time() + config.LLM_BREAKER_COOLDOWN_SECONDS
        logger.warning("llm breaker opened for %s seconds", config.LLM_BREAKER_COOLDOWN_SECONDS)


def record_success() -> None:
    global _FAILURES
    _FAILURES = 0


def _write_usage(
    conn: DbConnection, user_id: str, feature: str, *, prompt_tokens: int, completion_tokens: int,
    latency_ms: int, fallback: bool, error_code: str | None, masked_count: int,
) -> None:
    conn.execute(
        """
        INSERT INTO llm_usage
        (user_id, feature, provider, model, prompt_tokens, completion_tokens, latency_ms,
         status, fallback, error_code, masked_count, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id, feature, "openai-compatible", config.LLM_MODEL or "local",
            prompt_tokens, completion_tokens, latency_ms,
            "OK" if not error_code else "ERROR", 1 if fallback else 0, error_code,
            masked_count, now_str(),
        ),
    )


def available() -> bool:
    """网关当前可出网（配置齐全且未熔断）。"""
    return bool(config.LLM_BASE_URL and config.LLM_API_KEY and config.LLM_MODEL) and not _breaker_tripped()


def _post_chat(messages: list[dict], *, temperature: float) -> dict[str, Any]:
    """同步 POST /chat/completions；网络/HTTP 错误抛 ``GatewayError``。"""
    payload = json.dumps({
        "model": config.LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{config.LLM_BASE_URL}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.LLM_API_KEY}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=config.LLM_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


class GatewayError(RuntimeError):
    """出网调用失败（网络/HTTP/响应结构不符）。"""


def chat(
    conn: DbConnection,
    user_id: str,
    *,
    feature: str,
    messages: list[dict],
    temperature: float = 0.3,
    masked_count: int = 0,
) -> ChatResult:
    """调用模型；失败或未配置时返回 fallback=True 的空结果，不抛异常。"""
    started = time.monotonic()
    if not available():
        result = ChatResult("", 0, 0, 0, fallback=True, error_code=None if not config.LLM_BASE_URL else "BREAKER_OPEN")
        _write_usage(conn, user_id, feature, prompt_tokens=0, completion_tokens=0, latency_ms=0,
                     fallback=True, error_code=result.error_code, masked_count=masked_count)
        return result
    try:
        data = _post_chat(messages, temperature=temperature)
        content = str(data["choices"][0]["message"]["content"])
        usage = data.get("usage") or {}
        result = ChatResult(
            content=content,
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            latency_ms=int((time.monotonic() - started) * 1000),
            fallback=False,
            error_code=None,
        )
        record_success()
        _write_usage(conn, user_id, feature, prompt_tokens=result.prompt_tokens,
                     completion_tokens=result.completion_tokens, latency_ms=result.latency_ms,
                     fallback=False, error_code=None, masked_count=masked_count)
        return result
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError, OSError) as exc:
        # 单次重试
        try:
            data = _post_chat(messages, temperature=temperature)
            content = str(data["choices"][0]["message"]["content"])
            usage = data.get("usage") or {}
            result = ChatResult(
                content=content,
                prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(usage.get("completion_tokens", 0) or 0),
                latency_ms=int((time.monotonic() - started) * 1000),
                fallback=False,
                error_code=None,
            )
            record_success()
            _write_usage(conn, user_id, feature, prompt_tokens=result.prompt_tokens,
                         completion_tokens=result.completion_tokens, latency_ms=result.latency_ms,
                         fallback=False, error_code=None, masked_count=masked_count)
            return result
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError, OSError) as retry_exc:
            record_failure()
            code = type(retry_exc).__name__ if retry_exc else type(exc).__name__
            logger.warning("llm chat failed for %s: %s", feature, code)
            latency_ms = int((time.monotonic() - started) * 1000)
            _write_usage(conn, user_id, feature, prompt_tokens=0, completion_tokens=0,
                         latency_ms=latency_ms, fallback=True, error_code=code, masked_count=masked_count)
            return ChatResult("", 0, 0, latency_ms, fallback=True, error_code=code)
