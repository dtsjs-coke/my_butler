"""
기법 9개·거르개 3개·묶음 검증 — 네트워크·운영 data/ 를 쓰지 않습니다. 설계 5장, 13장.

기법마다: 사는 예, 조건을 하나씩만 어긴 예, 파는 예와 팔지 않는 예, 자료 부족, 설정 범위 양 끝.
기대값은 이 파일의 단순한 계산(sma, ema …)이나 손 계산으로 구합니다.
실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_methods.py
"""
import sys
from dataclasses import replace
from datetime import datetime, timezone

import test_trading_engine as h  # 가장 먼저: 네트워크 차단과 data/ 해시

from core.trading import engine  # noqa: E402
from core.trading.config_schema import validate_config  # noqa: E402
from core.trading.filters import FILTERS  # noqa: E402
from core.trading.indicators import SymbolCtx  # noqa: E402
from core.trading.methods.base import DATA_SHORT_ID, default_params  # noqa: E402
from core.trading.methods.registry import METHODS, PRESETS  # noqa: E402
from core.trading.models import Cost, round_price  # noqa: E402

check, DAY = h.check, h.DAY
NEW = ("bollinger_reversion", "opening_range", "volume_breakout", "trend_pullback", "ma_trend", "rsi2_dip",
       "volatility_breakout", "new_high", "macd_turn")
COST = Cost(0.1, 0.1, 0.0, 0.025, 0.02)


def near(a, b):
    return a is not None and b is not None and abs(a - b) < 1e-6


def params(method_id, **changes):
    return {**default_params(METHODS[method_id].spec.params, "US"), **changes}


def sma(values, n):
    return sum(values[-n:]) / n


def ema(values, n):
    out = values[0]
    for value in values[1:]:
        out += 2.0 / (n + 1) * (value - out)
    return out


def rsi(values, n):
    gain = loss = None
    for before, after in zip(values, values[1:]):
        up, down = max(after - before, 0.0), max(before - after, 0.0)
        gain = up if gain is None else gain + (up - gain) / n
        loss = down if loss is None else loss + (down - loss) / n
    return 100.0 if loss == 0 else 100.0 - 100.0 / (1.0 + gain / loss)


# ---------------------------------------------------------------- 도구
def rows_bars(rows, day=DAY):
    """[(o, h, l, c, v)] → 그 날 5분봉"""
    number = h.day_number(day.date)
    return h.bars_of([(day.open_ts + n * 300, *row, number) for n, row in enumerate(rows)])


def plain(closes, volumes=None):
    """종가 목록 → 5분봉 (시가 = 직전 종가, 고가·저가 = 둘 중 큰·작은 값)"""
    rows, before = [], closes[0]
    for n, close in enumerate(closes):
        rows.append((before, max(before, close), min(before, close), close, volumes[n] if volumes else 1000.0))
        before = close
    return rows


def ctx(bars, day=DAY):
    return SymbolCtx(bars, len(bars.t) - 1, day)


def daily(closes, highs=None, lows=None):
    """DAY 앞의 일봉"""
    dates = h.trading_dates(len(closes), "2024-01-01")
    assert dates[-1] < DAY.date
    return ctx(h.bars_of([(h.market_day(d).open_ts, c, highs[n] if highs else c, lows[n] if lows else c, c, 1e6,
                           h.day_number(d)) for n, (d, c) in enumerate(zip(dates, closes))]))


def entry(method_id, x, p, now=None):
    return METHODS[method_id].entry(x, p, DAY, now or DAY.open_ts + 300, None)


def leave(method_id, x, p, **pos):
    return METHODS[method_id].exit(x, p, h.position(method=method_id, **pos), COST)


def failed(result):
    return [c.id for c in result.checks if not c.ok]


def buys(label, result):
    check(f"{label}: 모든 조건이 맞으면 삼", result.signal is not None and not failed(result) and result.reason,
          str(result))


def blocks(label, result, check_id, count):
    """그 조건 하나만 틀리고, 검사 줄은 모두 남아 있어야 합니다."""
    bad = next((c for c in result.checks if not c.ok), None)
    check(f"{label}: '{check_id}' 만 어기면 사지 않음",
          result.signal is None and failed(result) == [check_id] and len(result.checks) == count
          and bad.note and result.reason == bad.note, f"{failed(result)} {len(result.checks)}줄")


def short(label, result):
    check(f"{label}: 자료 부족", result.signal is None and [c.id for c in result.checks] == [DATA_SHORT_ID]
          and result.reason, str(result))


# ---------------------------------------------------------------- 장중 기법
def test_bollinger():
    """볼린저밴드 되돌림"""
    p = params("bollinger_reversion", n=5, k=1.0)
    good = [100, 100, 100, 100, 100, 96, 98]
    result = entry("bollinger_reversion", ctx(rows_bars(plain(good))), p)
    buys("볼린저", result)
    # 지금 창 [100,100,100,96,98]: 평균 98.8, 표준편차 1.6 → 아래 띠 97.2
    check("볼린저: 아래 띠를 손 계산과 같게, 지정가는 현재가", near(result.checks[1].target, 97.2)
          and result.signal.price == 98 and near(result.signal.strength, 0.8 / 98), str(result))
    blocks("볼린저", entry("bollinger_reversion", ctx(rows_bars(plain([100, 96, 104, 96, 104, 100, 100]))), p),
           "was_below_band", 2)
    blocks("볼린저", entry("bollinger_reversion", ctx(rows_bars(plain([100, 100, 100, 100, 100, 96, 90]))), p),
           "back_inside_band", 2)

    x = ctx(rows_bars(plain(good)))
    sell = leave("bollinger_reversion", x, p, entry=90.0)
    check("볼린저: 가운데 평균선에 지정가 매도", sell.action == "limit" and near(sell.price, 98.8), str(sell))
    floor = leave("bollinger_reversion", x, p, entry=99.0)
    check("볼린저: 평균선이 본전보다 낮으면 본전(99×1.001/0.999 올림)", near(floor.price, 99.2), str(floor))
    off = leave("bollinger_reversion", x, {**p, "no_loss_take_profit": False}, entry=99.0)
    check("볼린저: 본전 규칙을 끄면 평균선 그대로", near(off.price, 98.8))
    young = ctx(rows_bars(plain([100] * 4)))
    check("볼린저: 평균선을 못 내면 팔지 않음", leave("bollinger_reversion", young, p).action == "hold")
    short("볼린저", entry("bollinger_reversion", young, p))


def test_opening_range():
    """시초가 범위 돌파"""
    p = params("opening_range")                     # 30분, 0.05%, 0.2%, 120분
    closes = [100, 101, 102, 101, 99, 100, 101.5]   # 처음 6개 봉: 최고 102, 최저 99
    x = ctx(rows_bars(plain(closes)))
    result = entry("opening_range", x, p, h.after(DAY, 7))
    buys("시초가", result)
    signal = result.signal
    check("시초가: 넘는 가격 102×1.0005, 손절선은 범위 최저 99, 상한 0.2%",
          (signal.kind, signal.trigger_base, signal.method_stop, signal.cap_pct, signal.price)
          == ("breakout", "price", 99.0, 0.2, None) and near(signal.trigger, 102 * 1.0005), str(signal))
    young = entry("opening_range", ctx(rows_bars(plain(closes[:5]))), p, h.after(DAY, 5))
    check("시초가: 범위를 재는 중이면 사지 않고 그 조건이 막음",
          young.signal is None and failed(young) == ["range_done"] and young.checks[0].value == 25, str(young))
    blocks("시초가", entry("opening_range", x, {**p, "until_min": 34}, h.after(DAY, 7)), "in_time", 3)
    check("시초가: 마지막 시간과 정확히 같으면 삼",
          entry("opening_range", x, {**p, "until_min": 35}, h.after(DAY, 7)).signal is not None)
    blocks("시초가", entry("opening_range", ctx(rows_bars(plain(closes[:6] + [103]))), p, h.after(DAY, 7)),
           "not_past_line", 3)

    previous = h.market_day("2026-01-02")
    old = rows_bars(plain([100] * 30), previous)
    today = rows_bars(plain(closes, [1000] * 6 + [3000]))
    both = h.Bars(*(h.np.concatenate([getattr(old, k), getattr(today, k)])
                    for k in ("t", "o", "h", "l", "c", "v", "day")), "synthetic")
    check("시초가: 세기는 거래량 / 앞 20봉 평균",
          near(entry("opening_range", ctx(both), p, h.after(DAY, 7)).signal.strength, 3.0))

    held = leave("opening_range", x, p)
    check("시초가: 기법 매도는 없음(손절선으로 지킴)", held.action == "hold" and held.reason)
    short("시초가", entry("opening_range", ctx(h.bars_of([])), p, h.after(DAY, 7)))

    for label, changes, bar, ok in (("봉의 배수", {"range_min": 30}, "15m", True),
                                    ("배수가 아님", {"range_min": 20}, "15m", False),
                                    ("봉보다 짧음", {"range_min": 5}, "15m", False),
                                    ("5분봉 5분", {"range_min": 5}, "5m", True),
                                    ("마지막 시간이 범위와 같음", {"range_min": 30, "until_min": 30}, "5m", False),
                                    ("마지막 시간이 범위보다 김", {"range_min": 30, "until_min": 35}, "5m", True)):
        raw = h.make_raw(on=("opening_range",), bar=bar)
        raw["methods"]["opening_range"]["params"].update(changes)
        cfg, errors = validate_config(raw)
        check(f"시초가 설정 검사: {label}", (cfg is not None) == ok, str(errors))


def test_volume_breakout():
    """거래량 동반 돌파"""
    p = params("volume_breakout", n=5, m=3)
    volumes = [1000] * 5 + [2500]

    def run(last, volume=2500):
        return entry("volume_breakout", ctx(rows_bars(plain([100, 101, 100, 101, 100, last], volumes[:5] + [volume]))), p)

    result = run(102)
    buys("거래량", result)
    check("거래량: 최고가 101, 필요 거래량 2000, 지정가 102×1.001, 세기 2.5",
          (result.checks[0].target, result.checks[1].target) == (101, 2000)
          and near(result.signal.price, 102 * 1.001) and near(result.signal.strength, 2.5), str(result))
    blocks("거래량", run(101), "above_high", 2)
    blocks("거래량", run(102, 1999), "volume_up", 2)
    check("거래량: 정확히 2배면 삼", run(102, 2000).signal is not None)

    fall = leave("volume_breakout", ctx(rows_bars(plain([100, 101, 100, 101, 100, 98]))), p)
    stay = leave("volume_breakout", ctx(rows_bars(plain([100, 101, 100, 101, 100, 100]))), p)
    check("거래량: 앞 3봉 최저(100) 아래면 시장가", fall.action == "market" and fall.price is None, str(fall))
    check("거래량: 최저가와 같으면 팔지 않음", stay.action == "hold" and stay.reason, str(stay))
    short("거래량", entry("volume_breakout", ctx(rows_bars(plain([100] * 5))), p))
    check("거래량: 거래가 없는 봉은 사지 않음", run(102, 0).signal is None)


def _pullback(closes, last=None, volumes=None):
    """60봉짜리 하루. last 는 마지막 봉 (o, h, l, c)."""
    rows = plain(closes, volumes)
    if last is not None:
        rows[-1] = (*last, 1000.0)
    return ctx(rows_bars(rows))


def test_trend_pullback():
    """추세 눌림목"""
    p = params("trend_pullback", fast=5, slow=20)
    up = [100 + 0.1 * n for n in range(59)] + [105.9]
    last = (105.7, 105.9, 105.3, 105.9)
    result = entry("trend_pullback", _pullback(up, last), p)
    buys("눌림목", result)
    fast, slow = ema(up, 5), ema(up, 20)
    values = [c.value for c in result.checks]
    check("눌림목: 평균선 값이 직접 계산과 같음, 지정가는 현재가",
          near(values[0], fast) and near(result.checks[0].target, slow) and near(result.checks[1].target, ema(up[:-5], 5))
          and result.signal.price == 105.9 and near(result.signal.strength, (fast - slow) / slow), str(result))

    # 오래 내린 뒤 조금 오름: 빠른 평균선이 아직 느린 선 아래. 낮은 값에 거래를 몰아 VWAP 을 낮춤
    down = [110 - 0.2 * n for n in range(51)] + [100.2, 100.4, 100.6, 100.8, 101.0, 101.2, 101.3, 101.4, 101.5]
    volumes = [1.0] * 60
    volumes[50] = 1e9
    low_cross = entry("trend_pullback", _pullback(down, (101.4, 101.5, ema(down, 5), 101.5), volumes), p)
    blocks("눌림목", low_cross, "fast_above_slow", 6)
    # 솟았다가 내려온 뒤: 빠른 평균선이 5봉 전보다 낮음
    spike = [100 + 0.1 * n for n in range(50)] + [108, 108, 108, 108, 108, 107, 106, 105.8, 105.6, 106.4]
    volumes = [1.0] * 60
    volumes[0] = 1e9                                # VWAP 을 처음 값(100)에 둠
    flat = entry("trend_pullback", _pullback(spike, (106.1, 106.4, 105.9, 106.4), volumes), p)
    blocks("눌림목", flat, "fast_rising", 6)
    heavy = [120.0] + up[1:]
    volumes = [1.0] * 60
    volumes[0] = 1e9
    blocks("눌림목", entry("trend_pullback", _pullback(heavy, last, volumes), p), "above_vwap", 6)
    blocks("눌림목", entry("trend_pullback", _pullback(up, (105.89, 105.9, 105.89, 105.9)), p), "touched_fast", 6)
    under = up[:-1] + [105.5]
    blocks("눌림목", entry("trend_pullback", _pullback(under, (105.4, 105.5, 105.3, 105.5)), p), "back_above_fast", 6)
    blocks("눌림목", entry("trend_pullback", _pullback(up, (105.9, 105.9, 105.3, 105.9)), p), "up_bar", 6)

    fall = leave("trend_pullback", _pullback(up[:-1] + [101.0]), p)
    stay = leave("trend_pullback", _pullback(up, last), p)
    check("눌림목: 느린 평균선 아래면 시장가", fall.action == "market", str(fall))
    check("눌림목: 위에 있으면 팔지 않음", stay.action == "hold" and stay.reason)
    short("눌림목", entry("trend_pullback", _pullback(up[:59]), p))


# ---------------------------------------------------------------- 일봉 기법
def test_ma_trend():
    """이동평균 추세"""
    p = params("ma_trend", fast=5, slow=20)
    up = [100] * 25 + [101, 102]
    result = entry("ma_trend", daily(up), p)
    buys("이평", result)
    check("이평: 값과 넘은 날, 지정가 102×1.005",
          near(result.checks[0].value, sma(up, 5)) and near(result.checks[0].target, sma(up, 20))
          and result.checks[1].value == 2 and near(result.signal.price, 102 * 1.005)
          and near(result.signal.strength, (sma(up, 5) - sma(up, 20)) / sma(up, 20)), str(result))
    check("이평: 정한 날 수와 같으면 삼", entry("ma_trend", daily(up), {**p, "fresh_days": 2}).signal is not None)
    blocks("이평", entry("ma_trend", daily(up), {**p, "fresh_days": 1}), "crossed_recently", 3)
    below = [100] * 20 + [110, 60, 60, 60, 90]      # 빠른 76 < 느린 94, 5일 전에 넘었음, 종가 90 > 76
    blocks("이평", entry("ma_trend", daily(below), p), "fast_above_slow", 3)
    blocks("이평", entry("ma_trend", daily([100] * 25 + [106, 101]), p), "close_above_fast", 3)

    check("이평: 빠른 평균이 아래면 시장가", leave("ma_trend", daily(below), p).action == "market")
    stay = leave("ma_trend", daily(up), p)
    check("이평: 위에 있으면 팔지 않음", stay.action == "hold" and stay.reason)
    short("이평", entry("ma_trend", daily([100] * 24), p))


def test_rsi2():
    """짧은 과매도"""
    p = params("rsi2_dip", trend=50)
    closes = [100 + n for n in range(60)] + [155, 152]
    result = entry("rsi2_dip", daily(closes), p)
    buys("과매도", result)
    value = rsi(closes, 2)
    check("과매도: 평균과 RSI 가 직접 계산과 같음, 세기 = 기준 − RSI",
          value < 10 and near(result.checks[0].target, sma(closes, 50)) and near(result.checks[1].value, value)
          and near(result.signal.strength, 10 - value) and near(result.signal.price, 152 * 1.005), str(result))
    blocks("과매도", entry("rsi2_dip", daily([300] * 30 + closes[30:]), p), "above_trend", 2)
    blocks("과매도", entry("rsi2_dip", daily(closes[:60]), p), "rsi_low", 2)

    check("과매도: 짧은 평균 위면 시장가", leave("rsi2_dip", daily(closes[:60]), p).action == "market")
    stay = leave("rsi2_dip", daily(closes), p)
    check("과매도: 아래면 팔지 않음", stay.action == "hold" and stay.reason)
    short("과매도", entry("rsi2_dip", daily(closes[:49]), p))


def test_volatility():
    """변동성 돌파"""
    p = params("volatility_breakout")
    x = daily([100, 103], highs=[101, 105], lows=[99, 101])
    result = entry("volatility_breakout", x, p)
    buys("변동성", result)
    s = result.signal
    check("변동성: 오늘 시가 + 0.5×4, 상한 0.3%, 세기 4/103",
          (s.kind, s.trigger_base, s.trigger, s.cap_pct, s.price) == ("breakout", "session_open", 2.0, 0.3, None)
          and near(s.strength, 4 / 103), str(s))
    blocks("변동성", entry("volatility_breakout", daily([100, 100]), p), "range_positive", 1)
    check("변동성: 다음 거래일이면 시장가", leave("volatility_breakout", x, p, days_held=1).action == "market")
    stay = leave("volatility_breakout", x, p, days_held=0)
    check("변동성: 산 날에는 팔지 않음", stay.action == "hold" and stay.reason)
    short("변동성", entry("volatility_breakout", ctx(h.bars_of([])), p))


def test_new_high():
    """신고가 돌파"""
    p = params("new_high", n=10, m=5)
    closes = [100, 101, 102, 103, 104, 110, 104, 103, 102, 101, 105]
    highs = [c + 1 for c in closes]
    lows = [c - 1 for c in closes]
    result = entry("new_high", daily(closes, highs, lows), p)
    buys("신고가", result)
    top = max(highs[-10:])
    s = result.signal
    check("신고가: 기준가는 어제까지 10일 최고(어제 포함), 상한 1%",
          (s.kind, s.trigger_base, s.trigger, s.cap_pct, s.price) == ("breakout", "price", top, 1.0, None)
          and near(s.strength, 105 / top), str(s))
    yesterday = entry("new_high", daily(closes, highs[:-1] + [120], lows), p)
    check("신고가: 어제 고가가 가장 높으면 그 값", yesterday.signal.trigger == 120)
    # 이 기법은 '넘으면 사는 주문'을 내는 것이라 자료가 있으면 따로 막는 조건이 없습니다

    before = min(lows[-6:-1])
    fall = leave("new_high", daily(closes + [before - 1], highs + [105], lows + [before - 2]), p)
    stay = leave("new_high", daily(closes, highs, lows), p)
    check("신고가: 그 전 5일 최저 아래로 끝나면 시장가", fall.action == "market", str(fall))
    check("신고가: 위면 팔지 않음", stay.action == "hold" and stay.reason)
    short("신고가", entry("new_high", daily(closes[:9]), p))


def _macd(closes):
    """(MACD 목록, 평균선 목록) 단순 계산"""
    fast = slow = closes[0]
    line = []
    for c in closes:
        fast += 2 / 13 * (c - fast)
        slow += 2 / 27 * (c - slow)
        line.append(fast - slow)
    mean, means = line[0], []
    for value in line:
        mean += 2 / 10 * (value - mean)
        means.append(mean)
    return line, means


def test_macd():
    """MACD 전환"""
    p = params("macd_turn")
    closes = [100] * 110 + [99, 105]
    result = entry("macd_turn", daily(closes), p)
    buys("MACD", result)
    line, mean = _macd(closes)
    check("MACD: 값이 직접 계산과 같음, 세기 (M−S)/C",
          near(result.checks[2].value, line[-1]) and near(result.checks[2].target, mean[-1])
          and near(result.checks[1].value, line[-2]) and near(result.signal.strength, (line[-1] - mean[-1]) / 105)
          and near(result.signal.price, 105 * 1.005), str(result))
    blocks("MACD", entry("macd_turn", daily([100] * 110 + [101, 105]), p), "was_not_above", 3)
    blocks("MACD", entry("macd_turn", daily([100] * 110 + [99, 99]), {**p, "trend": 0}), "above_signal", 2)
    high_before = [130] * 40 + [100] * 90 + [99, 105]
    blocks("MACD", entry("macd_turn", daily(high_before), {**p, "trend": 120}), "above_trend", 3)
    check("MACD: 큰 흐름을 끄면 그 조건 없이 삼",
          entry("macd_turn", daily(high_before), {**p, "trend": 0}).signal is not None)

    check("MACD: 평균선 아래면 시장가", leave("macd_turn", daily([100] * 110 + [99]), p).action == "market")
    stay = leave("macd_turn", daily(closes), p)
    check("MACD: 위면 팔지 않음", stay.action == "hold" and stay.reason)
    short("MACD", entry("macd_turn", daily([100] * 105), p))

    for label, changes, ok in (("trend 0", {"trend": 0}, True), ("trend 20", {"trend": 20}, True),
                               ("trend 19", {"trend": 19}, False), ("fast 가 slow 이상", {"fast": 30, "slow": 30}, False)):
        raw = h.make_raw(on=("macd_turn",))
        raw["methods"]["macd_turn"]["params"].update(changes)
        cfg, errors = validate_config(raw)
        check(f"MACD 설정 검사: {label}", (cfg is not None) == ok, str(errors))


# ---------------------------------------------------------------- 공통
def _long_data():
    days = [h.market_day(d) for d in h.trading_dates(12)]
    intraday = h.walk(5, days)
    dates = h.trading_dates(420, "2024-01-01")
    closes = [c for *_, c, _v in h._daily_walk(420)]
    daily_rows = h.bars_of([(h.market_day(d).open_ts, c, c * 1.01, c * 0.99, c, 1e6, h.day_number(d))
                            for d, c in zip(dates, closes)])
    return days, intraday, daily_rows


def _cut(bars, start, stop):
    return h.Bars(*(getattr(bars, k)[start:stop].copy() for k in ("t", "o", "h", "l", "c", "v", "day")), bars.source)


def test_needs_bars():
    """needs_bars 만큼 있으면 계산되고, 하나 모자라면 자료 부족"""
    days, intraday, daily_rows = _long_data()
    for method_id in NEW:
        method = METHODS[method_id]
        for label, changes in (("기본값", {}), ("최솟값", None)):
            p = params(method_id)
            if changes is None:
                p.update({s.key: s.min for s in method.spec.params if s.kind in ("int", "float")})
            need = method.spec.needs_bars(p)
            if method.spec.timeframe == "daily":
                bars, d, end = daily_rows, DAY, len(daily_rows.t)
            elif need == 1:
                bars, d, end = intraday, days[0], 1
            else:                                   # 여덟째 날의 열째 봉에서 끝냄
                bars, d, end = intraday, days[7], 7 * 78 + 10

            def answer(count):
                x = ctx(_cut(bars, end - count, end), d)
                return method.entry(x, p, d, d.open_ts + 3600, None)

            enough = [c.id for c in answer(need).checks]
            lacking = [c.id for c in answer(need - 1).checks]
            check(f"{method.spec.name} {label}: {need}봉이면 계산, {need - 1}봉이면 부족",
                  DATA_SHORT_ID not in enough and lacking == [DATA_SHORT_ID], f"{enough} / {lacking}")


def test_extremes():
    """설정 범위 양 끝에서 오류 없음"""
    days, intraday, daily_rows = _long_data()
    for method_id in NEW:
        method = METHODS[method_id]
        specs = method.spec.params
        sets = [params(method_id)]
        for end in ("min", "max"):
            sets.append(params(method_id, **{s.key: getattr(s, end) for s in specs if s.kind in ("int", "float")}))
        sets.append(params(method_id, **{s.key: not s.default for s in specs if s.kind == "bool"}))
        problems = []
        for p in sets:
            try:
                for i in range(-1, 600, 7):
                    is_daily = method.spec.timeframe == "daily"
                    bars = daily_rows if is_daily else intraday
                    j = min(i, len(bars.t) - 1)
                    d = DAY if is_daily else days[max(j, 0) // 78]
                    x = SymbolCtx(bars, j, d)
                    result = method.entry(x, p, d, d.open_ts + 3600, None)
                    if result.signal is not None and not result.signal.strength >= 0:
                        problems.append(("strength", result.signal.strength))
                    if j >= 0:
                        method.exit(x, p, h.position(method=method_id, days_held=1), COST)
            except Exception as e:                  # noqa: BLE001 - 어떤 오류든 실패로 셉니다
                problems.append(repr(e))
        check(f"{method.spec.name}: 양 끝 값에서 오류·음수 세기 없음", not problems, str(problems[:3]))


def test_vwap_like_old():
    """VWAP 되돌림이 (본전 규칙을 끄면) 옛 VwapStrategy 와 같은 신호"""
    import pandas as pd
    from core.vwap.strategy import VwapStrategy
    days = [h.market_day(d) for d in h.trading_dates(4)]
    bars = h.walk(13, days)
    frame = pd.DataFrame({"time": [datetime.fromtimestamp(int(t), tz=timezone.utc) for t in bars.t],
                          "open": bars.o, "high": bars.h, "low": bars.l, "close": bars.c, "volume": bars.v})
    old = VwapStrategy.calculate_vwap(frame, "23:30")
    p = params("vwap_reversion", no_loss_take_profit=False)
    method = METHODS["vwap_reversion"]
    cache, different, bought, sold = {}, 0, 0, 0
    for i in range(len(bars.t)):
        d = days[i // 78]
        x = SymbolCtx(bars, i, d, cache)
        part = old.iloc[:i + 1]
        flat = VwapStrategy.get_signals(part, 1.0, 1.0, 100.0, 0, 0)
        mine = method.entry(x, p, d, int(bars.t[i]) + 300, None).signal
        different += (flat["signal"] == "BUY") != (mine is not None)
        if mine is not None:
            bought += 1
            different += round_price("US", mine.price, "BUY") != flat["target_buy_price"]
        holding = VwapStrategy.get_signals(part, 1.0, 1.0, 100.0, 1, 100.0)
        out = method.exit(x, p, h.position(), COST)
        different += (holding["signal"] == "SELL") != (out.action == "limit")
        if out.action == "limit":
            sold += 1
            different += round_price("US", out.price, "SELL") != holding["target_sell_price"]
    check(f"옛 코드와 같음(매수 {bought}, 매도 {sold}자리)", different == 0 and bought and sold, f"{different}곳 다름")


def test_registry():
    """등록 순서, 묶음"""
    order = ["vwap_reversion", "bollinger_reversion", "opening_range", "volume_breakout", "trend_pullback",
             "swing_repeat", "ma_trend", "rsi2_dip", "volatility_breakout", "new_high", "macd_turn"]
    check("설계 순서로 등록", list(METHODS) == order, str(list(METHODS)))
    check("일봉 기법은 밤을 넘기고 하루 한 번", all(m.spec.holds_overnight and m.spec.once_per_day
                                       for m in METHODS.values() if m.spec.timeframe == "daily"))
    check("하루 한 번 사는 기법은 설명에도 적음", all(("하루에 한 번만 삽니다." in m.spec.how_buy) == m.spec.once_per_day
                                        for m in METHODS.values()))
    skipped = {(key, m.spec.name) for m in METHODS.values() for key in m.spec.skip_filters}
    check("거르개를 쓰지 않는 기법은 거르개 설명에도 적음",
          skipped and all(f"'{name}' 기법에는 쓰지 않습니다." in FILTERS[key].spec.summary for key, name in skipped), str(skipped))
    check("묶음 순서", [p.id for p in PRESETS] == ["intraday_dip", "intraday_trend", "daily_trend", "daily_dip", "swing"])
    grouped = [m for preset in PRESETS for m in preset.methods]
    check("묶음의 기법은 모두 등록돼 있고 겹치지 않음", set(grouped) <= set(METHODS) and len(set(grouped)) == len(grouped))
    check("설계대로 변동성 돌파만 어느 묶음에도 없음", set(METHODS) - set(grouped) == {"volatility_breakout"})
    for preset in PRESETS:
        cfg, errors = validate_config(h.make_raw(on=preset.methods))
        check(f"묶음 '{preset.name}'만 켠 설정이 검사를 통과", cfg is not None and preset.text, str(errors))


# ---------------------------------------------------------------- 거르개
def _rows(filter_id, family, x, index=None, **changes):
    item = FILTERS[filter_id]
    spec = METHODS["vwap_reversion" if family == "reversal" else "opening_range"].spec
    return item.check(x, None, index, spec, {**default_params(item.spec.params, "US"), **changes}, DAY, h.after(DAY, 40))


def test_filters():
    """거르개: 막는 때와 통과하는 때, 기법 갈래에 따라 반대"""
    straight_up = ctx(rows_bars(plain([100 + n for n in range(78)])))
    straight_down = ctx(rows_bars(plain([200 - n for n in range(78)])))
    still = ctx(rows_bars(plain([100] * 78)))
    for family, x, ok, label in (("reversal", straight_up, False, "되돌림은 센 추세(ADX 99 이상)를 막음"),
                                 ("reversal", still, True, "되돌림은 잠잠하면(ADX 0) 통과"),
                                 ("trend", straight_up, True, "추세 기법은 센 추세를 통과"),
                                 ("trend", still, False, "추세 기법은 잠잠하면 막음")):
        row = _rows("adx", family, x)[0]
        check(f"ADX: {label}", row.ok == ok and (row.value > 99 if x is straight_up else row.value == 0.0), str(row))
    for family, x, ok, value, label in (("reversal", straight_down, True, 0.0, "되돌림은 많이 내렸으면 통과"),
                                        ("reversal", still, False, 50.0, "되돌림은 덜 내렸으면 막음"),
                                        ("trend", still, True, 50.0, "추세 기법은 과열이 아니면 통과"),
                                        ("trend", straight_up, False, 100.0, "추세 기법은 과열이면 막음")):
        row = _rows("rsi", family, x)[0]
        check(f"RSI: {label}", row.ok == ok and near(row.value, value), str(row))
    young = ctx(rows_bars(plain([100] * 10)))
    check("ADX·RSI: 자료 부족", all(_rows(k, "trend", young)[0].id == DATA_SHORT_ID for k in ("adx", "rsi")))

    rising, falling, level = daily([100 + n for n in range(60)]), daily([200 - n for n in range(60)]), daily([100] * 60)
    check("시장 방향: 평균 위면 통과, 아래·같음이면 막음",
          [_rows("market_trend", "trend", still, index)[0].ok for index in (rising, falling, level)] == [True, False, False])
    check("시장 방향: 시장 일봉이 없거나 모자라면 자료 부족",
          all(_rows("market_trend", "trend", still, index)[0].id == DATA_SHORT_ID for index in (None, daily([100] * 49))))
    cfg, errors = validate_config(h.make_raw(market="KR", symbols=("005930",)))
    check("국내 계좌의 시장 상품 기본값", cfg is not None and cfg.filters["market_trend"].params["index"] == "069500")
    bad = h.make_raw()
    bad["filters"]["market_trend"]["params"]["index"] = "069500"
    check("미국 계좌에 국내 상품은 거부", validate_config(bad)[0] is None)


def test_filters_in_engine():
    """엔진에서: 파는 것은 막지 않고, rsi2_dip 에는 RSI 거르개를 쓰지 않음"""
    now = h.after(DAY, 5)
    on = {**h.NO_FILTERS, "filters__market_trend__on": True, "filters__adx__on": True, "filters__rsi__on": True}
    cfg = h.make_cfg(**on)
    rising = h.view_at(DAY, now, {"AAA": h.RISING})         # 시장 일봉이 없고 봉도 모자라 모두 막히는 상태
    held = engine.decide(cfg, rising, h.state_of(positions=[h.position()]))
    check("거르개가 켜져 있어도 매도 주문은 나감", h.ops(held) == [("place", "AAA", "SELL", "limit")], str(h.ops(held)))
    order = engine.decide(cfg, h.view_at(DAY, now, {"AAA": h.FALLING}), h.state_of(orders=[h.pending()]))
    check("걸려 있던 매수 주문은 취소", h.ops(order) == [("cancel", "AAA", "BUY", "limit")])

    closes = [100 + n for n in range(60)] + [155, 152]
    past = daily(closes)
    view = h.view_at(DAY, now, {"AAA": h.FALLING})
    view = replace(view, symbols={"AAA": replace(view.symbols["AAA"], daily=past)})
    cfg = h.make_cfg(on=("rsi2_dip",), filters__rsi__on=True, methods__rsi2_dip__params__trend=50, **h.NO_FILTERS)
    row = h.row(engine.decide(cfg, view, h.state_of()))
    check("rsi2_dip 은 RSI 거르개 없이 삼", row.reason_code == "ENTRY" and "filter:rsi2_dip:rsi" not in row.checks, str(row))


def test_all_filters_with_index():
    """시장 일봉까지 주고 모든 거르개를 켜도 뒤를 잘라 같은 판단 (사고파는 상태까지)"""
    days = [h.market_day(d) for d in h.trading_dates(6)]
    bars = h.walk(21, days)
    past = daily([70 + 0.1 * n for n in range(300)])      # 끝 가격을 장중 봉(약 100)에 맞춤
    for label, wide in (("기본 기준", False), ("ADX·RSI 기준을 가장 넓게", True)):
        raw = h.make_raw(on=tuple(METHODS), **h.LIVELY)
        if wide:
            h.all_filters(raw)
        for item in raw["filters"].values():
            item["on"] = True
        cfg, errors = validate_config(raw)
        different = []

        def watch(view, state, decision):
            i = int(h.np.searchsorted(bars.t, view.now)) - 1
            x = SymbolCtx(h.head(bars, i + 1), i, view.day)
            if engine.decide(cfg, replace(view, symbols={"AAA": replace(view.symbols["AAA"], ctx=x)}), state) != decision:
                different.append(view.now)

        _, done = h.simulate(cfg, {"AAA": bars}, days, daily=past, watch=watch, index=past)
        ok = not errors and not different and len(done) > 0
        check(f"{label}: 모든 판단이 같음(체결 {len(done)}건)", ok, f"{errors} {len(different)}번 다름")


if __name__ == "__main__":
    sys.exit(h.finish([
        test_bollinger, test_opening_range, test_volume_breakout, test_trend_pullback, test_ma_trend, test_rsi2,
        test_volatility, test_new_high, test_macd, test_needs_bars, test_extremes, test_vwap_like_old, test_registry,
        test_filters, test_filters_in_engine, test_all_filters_with_index]))
