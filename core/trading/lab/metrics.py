"""백테스트가 함께 쓰는 입력 검사, 수익·하락 계산, 화면용 다듬기."""
from __future__ import annotations

import math
from datetime import date

import numpy as np

from core.trading.config_schema import FieldError
from core.trading.models import Bars, Cost, money

CURVE_LIMIT = 1_000
TRADE_LIMIT = 2_000
XIRR_MIN_DAYS = 90
DIVIDEND_TAX_PCT = {"US": 15.0, "KR": 15.4}


class LabError(Exception):
    """입력이 틀렸거나 계산할 수 없음. errors 는 [FieldError(칸, 쉬운 한글 문장)]."""

    def __init__(self, errors: list[FieldError]):
        super().__init__(" ".join(e.message for e in errors))
        self.errors = errors


def fail(path: str, message: str) -> None:
    raise LabError([FieldError(path, message)])


# ---------------------------------------------------------------- 입력 검사
class Checker:
    """틀린 칸을 모았다가 한 번에 알립니다."""

    def __init__(self):
        self.errors: list[FieldError] = []

    def add(self, path: str, message: str) -> None:
        self.errors.append(FieldError(path, message))

    def number(self, value: object, path: str, name: str, low: float, high: float, low_open: bool = False) -> bool:
        ok = (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
              and (low < value if low_open else low <= value) and value <= high)
        if not ok:
            span = f"{low:,}보다 크고 {high:,} 이하" if low_open else f"{low:,}~{high:,}"
            self.add(path, f"{name}: {span}인 숫자여야 합니다.")
        return ok

    def flag(self, value: object, path: str, name: str) -> None:
        if not isinstance(value, bool):
            self.add(path, f"{name}: 켜기 또는 끄기만 고를 수 있습니다.")

    def choice(self, value: object, path: str, name: str, choices: tuple) -> bool:
        ok = isinstance(value, str) and value in choices
        if not ok:
            self.add(path, f"{name}: {', '.join(choices)} 중에서 골라 주세요.")
        return ok

    def day(self, value: object, path: str, name: str) -> date | None:
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        except (TypeError, ValueError):
            pass
        self.add(path, f"{name}: 날짜는 2026-01-05 처럼 적어 주세요.")
        return None

    def period(self, start: object, end: object, years: int) -> None:
        first, last = self.day(start, "start", "시작일"), self.day(end, "end", "마지막 날")
        if first and last:
            if last <= first:
                self.add("end", "마지막 날은 시작일보다 뒤여야 합니다.")
            elif (last - first).days > years * 365 + years // 4 + 1:
                self.add("start", f"기간은 {years}년까지만 계산합니다. 시작일을 늦춰 주세요.")

    def cost(self, cost: object) -> None:
        if not isinstance(cost, Cost):
            self.add("cost", "비용: 설정 모양이 올바르지 않습니다.")
            return
        for key, name in (("fee_buy_pct", "살 때 수수료"), ("fee_sell_pct", "팔 때 수수료"),
                          ("tax_sell_pct", "팔 때 세금"), ("slippage_side_pct", "체결 오차"),
                          ("limit_fill_buffer_pct", "지정가 체결 여유")):
            self.number(getattr(cost, key), f"cost.{key}", name, 0, 2)

    def done(self) -> None:
        if self.errors:
            raise LabError(self.errors)


def day_text(number: int) -> str:
    return date.fromordinal(int(number)).isoformat()


def check_bars(bars: object, path: str, name: str) -> Bars:
    """가격이 빠지거나 0 이하인 자료로는 계산하지 않습니다."""
    if not isinstance(bars, Bars) or len(bars.t) == 0:
        fail(path, f"{name}: 시세 자료가 없습니다.")
    for key in ("o", "h", "l", "c"):
        values = getattr(bars, key)
        if not (np.isfinite(values).all() and (values > 0).all()):
            fail(path, f"{name}: 시세에 잘못된 가격이 섞여 있어 계산하지 않습니다.")
    if not np.isfinite(bars.v).all() or (np.diff(bars.day) < 0).any() or (np.diff(bars.t) <= 0).any():
        fail(path, f"{name}: 시세의 순서나 거래량이 올바르지 않아 계산하지 않습니다.")
    return bars


def check_dividends(rows: object, path: str) -> list[tuple[str, float]]:
    out = []
    for item in rows or ():
        try:
            day, amount = item
            date.fromisoformat(day)
            if not (math.isfinite(amount) and amount >= 0):
                raise ValueError
        except (TypeError, ValueError):
            fail(path, "배당 자료의 모양이 올바르지 않습니다.")
        out.append((day, float(amount)))
    return sorted(out)


# ---------------------------------------------------------------- 수익과 하락
def xirr(flows: list[tuple[str, float]]) -> float | None:
    """[(날짜, 금액)] 의 연환산 수익률(%). 넣은 돈은 음수, 받은 돈은 양수. 찾지 못하면 None."""
    if not flows:
        return None
    base = date.fromisoformat(flows[0][0])
    rows = [((date.fromisoformat(d) - base).days / 365.0, amount) for d, amount in flows]

    def value(rate: float) -> float:
        # 가장 늦은 날 기준으로 계산합니다(이른 날 기준이면 손실이 아주 클 때 숫자가 넘칩니다)
        last = max(t for t, _ in rows)
        return sum(amount * (1.0 + rate) ** (last - t) for t, amount in rows)

    low, high = -0.9999, 10.0
    at_low, at_high = value(low), value(high)
    if at_low * at_high > 0:
        return None
    for _ in range(100):
        middle = (low + high) / 2.0
        at_middle = value(middle)
        if at_low * at_middle <= 0:
            high = middle
        else:
            low, at_low = middle, at_middle
    return (low + high) / 2.0 * 100.0


def max_drawdown_pct(values: list[float], flows: list[float] | None = None) -> float:
    """고점에서 가장 많이 내린 비율(0 또는 음수). flows 는 그날 새로 넣은 돈이며 그 영향은 뺍니다."""
    index = peak = 1.0
    worst = 0.0
    for i in range(1, len(values)):
        if values[i - 1] > 0:
            index *= (values[i] - (flows[i] if flows else 0.0)) / values[i - 1]
        peak = max(peak, index)
        worst = min(worst, index / peak - 1.0)
    return worst * 100.0


# ---------------------------------------------------------------- 화면용
def thin(points: list, limit: int = CURVE_LIMIT) -> list:
    """점이 너무 많으면 고르게 골라 limit 개로 줄입니다. 처음과 끝은 남깁니다."""
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    return [points[round(i * step)] for i in range(limit)]


def signed(market: str, value: float) -> str:
    """'+$12.30', '−8,100원' 처럼 부호를 붙인 금액."""
    return ("−" if value < 0 else "+") + money(market, abs(value))


def compare_text(market: str, name: str, final: float, other: float, invested: float) -> str:
    """'사팔사팔이 $122.22 더 벌었습니다.' 둘 다 손해면 '덜/더 잃었습니다', 이쪽만 손해면 '뒤졌습니다'."""
    diff = final - other
    if abs(diff) < (1.0 if market == "KR" else 0.005):
        return "두 방법의 결과가 같습니다."
    if final < invested and other < invested:
        word = "덜 잃었습니다" if diff > 0 else "더 잃었습니다"
    else:
        word = "더 벌었습니다" if diff > 0 else "뒤졌습니다" if final < invested else "덜 벌었습니다"
    return f"{name} {money(market, abs(diff))} {word}."
