"""지표 계산과, 기법이 시세를 보는 창(SymbolCtx) (설계 4장).

앞날의 봉을 볼 방법이 없습니다.
- SymbolCtx 는 '마지막으로 마감된 봉'의 위치 i 를 들고 있고, back 으로 과거만 볼 수 있습니다(음수면 오류).
- 모든 배열은 각 자리에서 그 자리까지의 값만 씁니다. 그래서 뒤를 잘라 내고 다시 계산해도 같습니다.

배열은 종목마다 한 번만 계산해 cache 에 둡니다. 백테스트는 같은 cache 로 i 만 옮깁니다.
값을 하나씩 꺼내는 일이 많아 numpy 배열 대신 파이썬 list 로 보관합니다(꺼내기가 훨씬 빠름). 모자란 자리는 None 입니다.
"""
from __future__ import annotations

from typing import Callable

import numpy as np

from core.trading.models import Bars, MarketDay, day_number

# 오늘 첫 봉이 장 시작보다 이만큼 늦으면 '장 시작부터의 봉'이 아니라고 봅니다
SESSION_START_GRACE_SEC = 300
# 이어서 계산하는 평균은 시작점의 영향이 1% 아래로 줄어들 만큼 봉이 쌓인 뒤에만 값을 냅니다
WILDER_WARMUP = 5      # RSI·ADX: n 의 5배
EMA_WARMUP = 3         # EMA·MACD: 두 배 빨리 줄어들므로 n 의 3배


# ---------------------------------------------------------------- 배열 계산
def _to_list(values: np.ndarray, first: int) -> list:
    """앞의 first 개는 None, 나머지는 파이썬 float."""
    first = min(first, len(values))
    return [None] * first + values[first:].tolist()


def _windows(values: np.ndarray, n: int):
    """창 길이 n 의 각 칸을 '한 칸씩 밀린 배열' n 개로 차례로 돌려줍니다(모두 길이 N-n+1)."""
    last = len(values) - n + 1
    for k in range(n):
        yield values[k:k + last]


def _rolling_sum(values: np.ndarray, n: int) -> np.ndarray:
    total = np.zeros(len(values) - n + 1)
    for part in _windows(values, n):
        total += part
    return total


def _rolling(values: np.ndarray, n: int, work: Callable[[np.ndarray, int], np.ndarray]) -> list:
    if n < 1:
        raise ValueError("기간은 1 이상이어야 합니다")
    if len(values) < n:
        return [None] * len(values)
    return [None] * (n - 1) + work(values, n).tolist()


def _mean(values: np.ndarray, n: int) -> np.ndarray:
    return _rolling_sum(values, n) / n


def _std(values: np.ndarray, n: int) -> np.ndarray:
    mean = _mean(values, n)
    total = np.zeros(len(mean))
    for part in _windows(values, n):
        total += (part - mean) ** 2
    return np.sqrt(total / n)


def _max(values: np.ndarray, n: int) -> np.ndarray:
    best = np.full(len(values) - n + 1, -np.inf)
    for part in _windows(values, n):
        np.maximum(best, part, out=best)
    return best


def _min(values: np.ndarray, n: int) -> np.ndarray:
    return -_max(-values, n)


def _smooth(values: np.ndarray, alpha: float) -> np.ndarray:
    """첫 값에서 시작해 이어 가는 평균. pandas ewm(alpha, adjust=False).mean() 과 같은 식."""
    out = []
    prev = None
    for value in values.tolist():
        prev = value if prev is None else (1.0 - alpha) * prev + alpha * value
        out.append(prev)
    return np.array(out, dtype=float)


def _ema(values: np.ndarray, n: int) -> np.ndarray:
    return _smooth(values, 2.0 / (n + 1))


def _rsi(close: np.ndarray, n: int) -> list:
    delta = np.diff(close)
    gain = _smooth(np.maximum(delta, 0.0), 1.0 / n).tolist()
    loss = _smooth(np.maximum(-delta, 0.0), 1.0 / n).tolist()
    out: list = [None]
    for up, down in zip(gain, loss):
        if down > 0:
            out.append(100.0 - 100.0 / (1.0 + up / down))
        else:
            out.append(100.0 if up > 0 else 50.0)      # 전혀 움직이지 않았으면 가운데 값
    warmup = WILDER_WARMUP * n
    return [None] * min(warmup - 1, len(close)) + out[warmup - 1:]


def _adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int) -> list:
    size = len(close)
    tr = high - low
    plus = np.zeros(size)
    minus = np.zeros(size)
    if size > 1:
        tr[1:] = np.maximum(tr[1:], np.maximum(np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1])))
        up, down = high[1:] - high[:-1], low[:-1] - low[1:]
        plus[1:] = np.where((up > down) & (up > 0), up, 0.0)
        minus[1:] = np.where((down > up) & (down > 0), down, 0.0)
    alpha = 1.0 / n
    atr = _smooth(tr, alpha)
    safe_atr = np.where(atr > 0, atr, 1.0)             # 범위가 0이면 움직임도 0이라 나눈 값이 0이 됨
    plus_di = 100.0 * _smooth(plus, alpha) / safe_atr
    minus_di = 100.0 * _smooth(minus, alpha) / safe_atr
    total = plus_di + minus_di
    dx = 100.0 * np.abs(plus_di - minus_di) / np.where(total > 0, total, 1.0)
    return _to_list(_smooth(dx, alpha), WILDER_WARMUP * n - 1)


def _macd(close: np.ndarray, fast: int, slow: int, signal: int) -> list:
    line = _ema(close, fast) - _ema(close, slow)
    average = _ema(line, signal)
    first = min(EMA_WARMUP * (slow + signal) - 1, len(close))
    return [None] * first + list(zip(line[first:].tolist(), average[first:].tolist()))


def _session(bars: Bars) -> tuple[list, list, list]:
    """거래일마다 처음부터 쌓은 값: (그 날 첫 봉 위치, VWAP, 표준편차). 거래량이 아직 없으면 None."""
    first, vwaps, sds = [], [], []
    day = None
    start = 0
    sum_pv = sum_v = sum_sq = 0.0
    for i, (d, c, v) in enumerate(zip(bars.day.tolist(), bars.c.tolist(), bars.v.tolist())):
        if d != day:
            day, start = d, i
            sum_pv = sum_v = sum_sq = 0.0
        first.append(start)
        sum_pv += c * v
        sum_v += v
        if sum_v > 0:
            vwap = sum_pv / sum_v
            sum_sq += v * (c - vwap) ** 2
            vwaps.append(vwap)
            sds.append((sum_sq / sum_v) ** 0.5)
        else:
            vwaps.append(None)
            sds.append(None)
    return first, vwaps, sds


# ---------------------------------------------------------------- 기법이 보는 창
class SymbolCtx:
    """한 종목의 '지금까지' 시세. 모든 값은 자료가 모자라면 None 입니다.

    bars  : 봉 묶음. 백테스트에서는 뒤쪽 봉이 더 들어 있어도 i 뒤는 볼 수 없습니다.
    i     : 마지막으로 마감된 봉의 위치(-1 = 아직 없음)
    day   : 판단하는 거래일. 오늘 누적 지표는 이 날의 봉이 있을 때만 값을 냅니다.
    cache : 같은 bars 로 i 만 옮길 때 함께 쓰는 보관함. 다른 bars 와 섞어 쓰면 오류입니다.
    """
    __slots__ = ("_bars", "_i", "_day", "_cache", "_today")

    def __init__(self, bars: Bars, i: int, day: MarketDay, cache: dict | None = None):
        if not -1 <= i < len(bars.t):
            raise ValueError("봉 위치가 범위를 벗어났습니다")
        cache = {} if cache is None else cache
        if cache.setdefault("bars", bars) is not bars:
            raise ValueError("다른 봉 묶음의 cache 를 함께 쓸 수 없습니다")
        self._bars, self._i, self._day, self._cache = bars, i, day, cache
        self._today = day_number(day.date)

    @property
    def market(self) -> str:
        return self._day.market

    @property
    def day(self) -> MarketDay:
        return self._day

    # ---- 꺼내기
    def _at(self, key, back: int, compute: Callable[[], list]):
        if back < 0:
            raise ValueError("back 은 0 이상이어야 합니다(앞날의 봉은 볼 수 없습니다)")
        j = self._i - back
        if j < 0:
            return None
        values = self._cache.get(key)
        if values is None:
            values = self._cache[key] = compute()
        return values[j]

    def o(self, back: int = 0) -> float | None:
        return self._at("o", back, self._bars.o.tolist)

    def h(self, back: int = 0) -> float | None:
        return self._at("h", back, self._bars.h.tolist)

    def l(self, back: int = 0) -> float | None:
        return self._at("l", back, self._bars.l.tolist)

    def c(self, back: int = 0) -> float | None:
        return self._at("c", back, self._bars.c.tolist)

    def v(self, back: int = 0) -> float | None:
        return self._at("v", back, self._bars.v.tolist)

    # ---- 평균과 범위
    def sma(self, n: int, back: int = 0) -> float | None:
        return self._at(("sma", n), back, lambda: _rolling(self._bars.c, n, _mean))

    def std(self, n: int, back: int = 0) -> float | None:
        """표준편차(ddof=0)."""
        return self._at(("std", n), back, lambda: _rolling(self._bars.c, n, _std))

    def ema(self, n: int, back: int = 0) -> float | None:
        return self._at(("ema", n), back, lambda: _to_list(_ema(self._bars.c, n), EMA_WARMUP * n - 1))

    def highest(self, n: int, back: int = 1) -> float | None:
        """고가 n 개의 최고. 기본 back=1 은 지금 봉을 뺍니다."""
        return self._at(("highest", n), back, lambda: _rolling(self._bars.h, n, _max))

    def lowest(self, n: int, back: int = 1) -> float | None:
        return self._at(("lowest", n), back, lambda: _rolling(self._bars.l, n, _min))

    def avg_volume(self, n: int, back: int = 1) -> float | None:
        return self._at(("avg_volume", n), back, lambda: _rolling(self._bars.v, n, _mean))

    def avg_value(self, n: int, back: int = 1) -> float | None:
        """평균 거래대금(종가 × 거래량)."""
        return self._at(("avg_value", n), back, lambda: _rolling(self._bars.c * self._bars.v, n, _mean))

    # ---- 이어서 계산하는 지표
    def rsi(self, n: int, back: int = 0) -> float | None:
        return self._at(("rsi", n), back, lambda: _rsi(self._bars.c, n))

    def adx(self, n: int, back: int = 0) -> float | None:
        return self._at(("adx", n), back, lambda: _adx(self._bars.h, self._bars.l, self._bars.c, n))

    def macd(self, fast: int, slow: int, signal: int, back: int = 0) -> tuple[float, float] | None:
        """(MACD, MACD 의 평균선)."""
        return self._at(("macd", fast, slow, signal), back, lambda: _macd(self._bars.c, fast, slow, signal))

    # ---- 오늘 누적
    def _session_part(self, part: int, back: int):
        """오늘 봉이고 장 시작부터 봉이 있을 때만 값을 냅니다. 어제 값은 내지 않습니다."""
        day = self._at("day", back, self._bars.day.tolist)
        if day != self._today:
            return None
        if "session" not in self._cache:
            self._cache["session"] = _session(self._bars)
        session = self._cache["session"]
        j = self._i - back
        if int(self._bars.t[session[0][j]]) >= self._day.open_ts + SESSION_START_GRACE_SEC:
            return None
        return session[part][j]

    def vwap(self, back: int = 0) -> float | None:
        return self._session_part(1, back)

    def vwap_sd(self, back: int = 0) -> float | None:
        return self._session_part(2, back)

    def session_bars(self) -> int:
        """오늘 마감된 봉 수. 장 시작 봉이 빠져 있으면 0."""
        first = self._session_part(0, 0)
        return 0 if first is None else self._i - first + 1

    def session_range(self, minutes: int, now: int) -> tuple[float, float] | None:
        """장 시작 뒤 minutes 분 동안의 (최고가, 최저가). 그 시간이 다 지나기 전에는 None."""
        end = self._day.open_ts + minutes * 60
        first = self._session_part(0, 0)
        if first is None or now < end:
            return None
        stop = self._i + 1
        inside = first + int(np.searchsorted(self._bars.t[first:stop], end))
        return float(self._bars.h[first:inside].max()), float(self._bars.l[first:inside].min())

    # ---- 일봉에서 거래일 세기
    def days_since(self, day: str) -> int:
        """그 날을 포함해 지금까지 마감된 거래일 수(일봉일 때만 뜻이 있음)."""
        start = int(np.searchsorted(self._bars.day[:self._i + 1], day_number(day)))
        return self._i + 1 - start
