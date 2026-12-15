"""Beijing time helpers. The API contract always uses `YYYY-MM-DD HH:mm:ss`."""

from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
FMT = "%Y-%m-%d %H:%M:%S"


def now() -> datetime:
    return datetime.now(BEIJING)


def now_str() -> str:
    return now().strftime(FMT)


def fmt(value: datetime) -> str:
    return value.astimezone(BEIJING).strftime(FMT)


def parse(value: str | None) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, FMT).replace(tzinfo=BEIJING)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)  # 3.11+ accepts a trailing "Z"
    except ValueError as exc:
        raise ValueError(f"无法解析时间：{value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING)
    return parsed.astimezone(BEIJING)


def epoch_in(seconds: int) -> int:
    return int(now().timestamp()) + seconds


def is_past(value: str | None) -> bool:
    parsed = parse(value)
    return parsed is not None and parsed <= now()
