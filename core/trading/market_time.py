"""거래일과 정규장 시각 (설계 8.2장).

- 시각은 UTC epoch 초, 거래일은 그 시장 현지 날짜 'YYYY-MM-DD' 입니다.
- 시간대 자료(tzdata)가 없는 곳에서도 같게 동작하도록 한국(+9)과 뉴욕(-5, 서머타임 -4)을 직접 계산합니다.
- rule_day 는 장 운영 정보를 받지 못했을 때 쓰는 기본 규칙입니다. 평일이면 여는 것으로 보므로 공휴일과 조기 마감은 모릅니다.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from core.trading.models import MARKETS, MarketDay

KST = timezone(timedelta(hours=9))
KR_AUCTION_SEC = 600          # 국내 정규장 마지막 10분은 종가 단일가
_SESSION = {"US": ((9, 30), (16, 0)), "KR": ((9, 0), (15, 30))}


def _nth_sunday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def us_is_dst(day: date) -> bool:
    """뉴욕 날짜 day 의 장중이 서머타임인지 (3월 둘째 일요일 ~ 11월 첫째 일요일 전)."""
    return _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1)


def utc_offset(market: str, day: date) -> timedelta:
    if market not in MARKETS:
        raise ValueError("시장은 US 또는 KR 이어야 합니다")
    if market == "KR":
        return timedelta(hours=9)
    return timedelta(hours=-4 if us_is_dst(day) else -5)


def local_date(market: str, ts: float) -> str:
    """그 시각의 시장 현지 날짜."""
    utc = datetime.fromtimestamp(ts, timezone.utc)
    day = (utc + utc_offset(market, (utc - timedelta(hours=5)).date())).date()
    return day.isoformat()


def at(market: str, day: str, hour: int, minute: int = 0) -> int:
    """현지 날짜의 현지 시각 → UTC epoch 초."""
    d = date.fromisoformat(day)
    local = datetime(d.year, d.month, d.day, hour, minute, tzinfo=timezone(utc_offset(market, d)))
    return int(local.timestamp())


def shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def is_weekend(day: str) -> bool:
    return date.fromisoformat(day).weekday() >= 5


def make_day(market: str, day: str, open_ts: int, close_ts: int, source: str) -> MarketDay:
    trade_end = close_ts - KR_AUCTION_SEC if market == "KR" else close_ts
    return MarketDay(market, day, int(open_ts), int(close_ts), int(trade_end), source)


def rule_day(market: str, day: str) -> MarketDay | None:
    """평일이면 기본 정규장 시각, 주말이면 None."""
    if is_weekend(day):
        return None
    start, end = _SESSION[market]
    return make_day(market, day, at(market, day, *start), at(market, day, *end), "rule")


def parse_iso(text: object) -> int:
    """시간대가 붙은 ISO 8601 시각 → UTC epoch 초. 읽을 수 없으면 ValueError."""
    if not isinstance(text, str):
        raise ValueError("시각이 없습니다")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("시간대가 없는 시각입니다")
    return int(parsed.timestamp())


def to_iso(ts: float) -> str:
    """토스에 보낼 시각(KST)."""
    return datetime.fromtimestamp(int(ts), KST).isoformat(timespec="seconds")
