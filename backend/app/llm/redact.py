"""M9 出网脱敏：把 prompt 里的敏感值替换为占位符，返回后还原。

模式：手机号、身份证号、邮箱、银行卡（13-19 位数字）、URL。
库内字典：员工姓名与门店名（调用方从数据库读出后传入）。
脱敏只记长度（``masked_count``），不保留原文对照。
"""

from __future__ import annotations

import re

# 手机号：1 开头 11 位（前后不是数字）
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 身份证：18 位（末位可为 X）
_ID_CARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
# 邮箱
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# 银行卡：13-19 位连续数字（放在身份证/手机之后，避免误吞短号）
_BANK_CARD = re.compile(r"(?<!\d)\d{13,19}(?!\d)")
# URL
_URL = re.compile(r"https?://[^\s，。；\"'<>]+")


def redact(text: str, dictionary: list[str] | None = None) -> tuple[str, dict[str, str]]:
    """把 ``text`` 里的敏感值替换为 ``{{REDn}}`` 占位符。

    返回 ``(masked_text, mapping)``；``mapping`` 仅用于本次调用的还原，
    不落库。
    """
    mapping: dict[str, str] = {}

    def _stash(value: str) -> str:
        key = f"{{{{RED{len(mapping)}}}}}"
        mapping[key] = value
        return key

    def _sub(pattern: re.Pattern) -> None:
        nonlocal text
        text = pattern.sub(lambda m: _stash(m.group(0)), text)

    for pattern in (_PHONE, _ID_CARD, _EMAIL, _URL, _BANK_CARD):
        _sub(pattern)
    for word in sorted(dictionary or [], key=len, reverse=True):
        if word and word in text:
            text = text.replace(word, _stash(word))
    return text, mapping


def restore(text: str, mapping: dict[str, str]) -> str:
    """把占位符还原为原文（用于把模型输出中的占位符换回敏感值）。"""
    for key, value in mapping.items():
        if key in text:
            text = text.replace(key, value)
    return text
