"""일봉 기법 5개 (설계 5.2장): 이동평균 추세, 짧은 과매도, 변동성 돌파, 신고가 돌파, MACD 전환.

x 는 전 거래일까지의 일봉입니다(x.c() = 어제 종가). 정한 주문은 오늘 정규장에 냅니다. 모두 하루 한 번만 삽니다.
"""
from __future__ import annotations

from typing import Mapping

from core.trading.indicators import SymbolCtx
from core.trading.methods.base import (MethodSpec, ParamSpec, data_short, hold, no_entry, slow_above_fast)
from core.trading.models import (Check, Cost, EntryResult, EntrySignal, ExitResult, LastExit, MarketDay, Position,
                                 money, money_unit)

_CHASE = ParamSpec("chase_pct", "더 줄 수 있는 폭", "float", 0.5, 0, 3, 0.1,
                   "어제 끝난 가격보다 이만큼 높은 가격까지만 삽니다. 시작부터 크게 오르면 사지 않습니다.", "%")


def _near_open(close: float, p: Mapping, strength: float) -> EntrySignal:
    """시가 근처 지정가."""
    return EntrySignal("limit", close * (1.0 + p["chase_pct"] / 100.0), strength=strength)


class MaTrend:
    spec = MethodSpec(
        id="ma_trend", name="이동평균 추세", timeframe="daily", family="trend", holds_overnight=True,
        params=(
            ParamSpec("fast", "빠른 평균의 날 수", "int", 20, 5, 100, 1, "최근 흐름을 보는 평균입니다.", "일"),
            ParamSpec("slow", "느린 평균의 날 수", "int", 60, 20, 250, 1,
                      "긴 흐름을 보는 평균입니다. 빠른 쪽보다 커야 합니다.", "일"),
            ParamSpec("fresh_days", "넘어선 지 며칠까지 살지", "int", 5, 1, 60, 1,
                      "빠른 평균이 느린 평균을 위로 넘은 지 이 날 수 안일 때만 삽니다.", "일"),
            _CHASE,
        ),
        needs_bars=lambda p: p["slow"] + p["fresh_days"],
        once_per_day=True,
        check_params=slow_above_fast,
        summary="최근 평균 가격이 더 긴 기간의 평균 가격보다 높아지면 오르는 흐름이 시작됐다고 보고 삽니다. 며칠에서 "
                "몇 달까지 들고 있을 수 있습니다.",
        how_buy="빠른 평균이 느린 평균을 위로 넘은 지 얼마 안 됐고 가격이 빠른 평균 위에 있으면, 어제 끝난 가격 "
                "근처에 사는 주문을 냅니다. 하루에 한 번만 삽니다.",
        how_sell="빠른 평균이 느린 평균보다 낮아지면 지금 가격에 팝니다.",
        good_when="크게 오르는 장에서 오래 버티는 것이 장점입니다.",
        bad_when="옆으로 가는 장에서는 비싸게 사고 싸게 파는 일이 되풀이됩니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        fast_n, slow_n, fresh = p["fast"], p["slow"], p["fresh_days"]
        if x.sma(slow_n, fresh) is None or x.sma(fast_n, fresh) is None:
            return no_entry(data_short(f"일봉이 {slow_n + fresh}일보다 적어 평균을 계산할 수 없습니다."))

        close, fast, slow = x.c(), x.sma(fast_n), x.sma(slow_n)
        # 빠른 평균이 느린 평균을 위로 넘은 가장 최근 날. 1 = 어제
        crossed = next((back + 1 for back in range(fresh)
                        if x.sma(fast_n, back) > x.sma(slow_n, back)
                        and x.sma(fast_n, back + 1) <= x.sma(slow_n, back + 1)), None)
        unit = money_unit(x.market)
        checks = (
            Check("fast_above_slow", "빠른 평균이 느린 평균 위", fast, slow, ">", fast > slow, unit,
                  f"빠른 평균({money(x.market, fast)})이 느린 평균({money(x.market, slow)}) 위에 있지 않습니다."),
            Check("crossed_recently", "최근에 위로 넘어섬(지난 거래일)", crossed, fresh, "<=", crossed is not None, "일",
                  f"최근 {fresh}일 안에 빠른 평균이 느린 평균을 위로 넘은 적이 없습니다."),
            Check("close_above_fast", "어제 끝난 가격이 빠른 평균 위", close, fast, ">", close > fast, unit,
                  f"어제 끝난 가격({money(x.market, close)})이 빠른 평균({money(x.market, fast)}) 위에 있지 않습니다."),
        )
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        strength = max(0.0, (fast - slow) / slow) if slow > 0 else 0.0
        return EntryResult(checks, _near_open(close, p, strength), "오르는 흐름이 막 시작돼 어제 끝난 가격 근처에서 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        fast, slow = x.sma(p["fast"]), x.sma(p["slow"])
        if fast is None or slow is None:
            return hold(data_short(f"일봉이 {p['slow']}일보다 적어 평균을 계산할 수 없습니다."))
        fell = Check("fast_below_slow", "빠른 평균이 느린 평균 아래", fast, slow, "<", fast < slow, money_unit(x.market),
                     f"빠른 평균({money(x.market, fast)})이 아직 느린 평균({money(x.market, slow)}) 아래로 가지 않아 기다립니다.")
        if not fell.ok:
            return hold(fell)
        return ExitResult((fell,), "market", None, "빠른 평균이 느린 평균 아래로 내려가 팝니다.")


class Rsi2Dip:
    spec = MethodSpec(
        id="rsi2_dip", name="짧은 과매도", timeframe="daily", family="reversal", holds_overnight=True,
        params=(
            ParamSpec("n", "RSI 날 수", "int", 2, 2, 5, 1, "급한 하락을 찾는 RSI의 기간입니다.", "일"),
            ParamSpec("buy_below", "RSI가 이 값보다 낮으면 사기", "float", 10, 1, 30, 1,
                      "값이 낮을수록 더 급하게 내렸을 때만 삽니다."),
            ParamSpec("trend", "큰 흐름을 보는 날 수", "int", 200, 50, 250, 10,
                      "이 기간의 평균보다 위에 있을 때만 삽니다.", "일"),
            ParamSpec("exit", "팔 때 보는 짧은 평균의 날 수", "int", 5, 3, 20, 1,
                      "가격이 이 평균 위로 올라오면 팝니다.", "일"),
            _CHASE,
        ),
        needs_bars=lambda p: max(p["trend"], 5 * p["n"], p["exit"]),
        once_per_day=True,
        skip_filters=("rsi",),
        summary="오래 오르고 있는 종목이 며칠 사이 급하게 내렸을 때 삽니다. 긴 평균선으로 큰 흐름을 확인합니다.",
        how_buy="어제 끝난 가격이 긴 평균선 위이고 짧은 RSI가 아주 낮으면, 어제 끝난 가격 근처에 사는 주문을 냅니다. "
                "하루에 한 번만 삽니다.",
        how_sell="짧은 평균선 위로 올라오면 지금 가격에 팝니다.",
        good_when="오르는 흐름의 잠깐 하락에 맞습니다.",
        bad_when="큰 하락이 시작되는 첫 며칠에도 똑같은 모습이라 사게 되는 것이 약점입니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        average, rsi = x.sma(p["trend"]), x.rsi(p["n"])
        if average is None or rsi is None or x.sma(p["exit"]) is None:
            need = max(p["trend"], 5 * p["n"], p["exit"])
            return no_entry(data_short(f"일봉이 {need}일보다 적어 계산할 수 없습니다."))

        close, line = x.c(), p["buy_below"]
        checks = (
            Check("above_trend", f"어제 끝난 가격이 {p['trend']}일 평균 위", close, average, ">", close > average,
                  money_unit(x.market),
                  f"어제 끝난 가격({money(x.market, close)})이 {p['trend']}일 평균({money(x.market, average)}) 위에 있지 않습니다."),
            Check("rsi_low", f"{p['n']}일 RSI가 충분히 낮음", rsi, line, "<", rsi < line, "",
                  f"아직 급하게 내리지 않았습니다. {p['n']}일 RSI가 {rsi:.1f}입니다({line:g}보다 낮아야 삽니다)."),
        )
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        return EntryResult(checks, _near_open(close, p, max(0.0, line - rsi)),
                           "오르는 흐름에서 급하게 내려 어제 끝난 가격 근처에서 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        average = x.sma(p["exit"])
        if average is None:
            return hold(data_short(f"일봉이 {p['exit']}일보다 적어 짧은 평균을 계산할 수 없습니다."))
        close = x.c()
        rose = Check("above_exit", f"어제 끝난 가격이 {p['exit']}일 평균 위", close, average, ">", close > average,
                     money_unit(x.market),
                     f"어제 끝난 가격({money(x.market, close)})이 아직 {p['exit']}일 평균({money(x.market, average)}) "
                     "위로 올라오지 않아 기다립니다.")
        if not rose.ok:
            return hold(rose)
        return ExitResult((rose,), "market", None, f"가격이 {p['exit']}일 평균 위로 올라와 팝니다.")


class VolatilityBreakout:
    spec = MethodSpec(
        id="volatility_breakout", name="변동성 돌파", timeframe="daily", family="trend", holds_overnight=True,
        params=(
            ParamSpec("k", "어제 움직인 폭의 몇 배를 오르면 살지", "float", 0.5, 0.1, 1.5, 0.1,
                      "오늘 시작 가격에서 어제 움직인 폭의 이 배수만큼 오르면 삽니다.", "배"),
            ParamSpec("cap_pct", "더 줄 수 있는 폭", "float", 0.3, 0.05, 2, 0.05,
                      "넘는 가격보다 이만큼 높은 가격까지만 삽니다.", "%"),
        ),
        needs_bars=lambda p: 1,
        once_per_day=True,
        summary="어제 하루 움직인 폭을 재고, 오늘 시작 가격에서 그 폭의 일부만큼 오르면 삽니다. 하루 이상 들고 가지 "
                "않아 단순합니다.",
        how_buy="오늘 시작 가격보다 어제 움직인 폭의 정한 배수만큼 오르면 사는 주문을 냅니다. 하루에 한 번만 삽니다.",
        how_sell="다음 거래일 시작에 무조건 팝니다.",
        good_when="하루 힘이 다음 날 아침까지 이어지는 종목에 맞습니다.",
        bad_when="거래가 잦아 비용이 많이 듭니다. 밤사이 나쁜 소식에 그대로 노출됩니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        high, low, close = x.h(), x.l(), x.c()
        if high is None:
            return no_entry(data_short("어제 일봉이 없어 움직인 폭을 잴 수 없습니다."))
        span = high - low
        moved = Check("range_positive", "어제 움직인 폭이 있음", span, 0.0, ">", span > 0, money_unit(x.market),
                      "어제 가격이 전혀 움직이지 않아 사지 않습니다.")
        if not moved.ok:
            return no_entry(moved)
        strength = span / close if close > 0 else 0.0
        signal = EntrySignal("breakout", None, "session_open", p["k"] * span, p["cap_pct"], strength)
        return EntryResult((moved,), signal,
                           f"오늘 시작 가격에서 어제 움직인 폭({money(x.market, span)})의 {p['k']:g}배만큼 오르면 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        next_day = Check("next_day", "산 뒤 지난 거래일", pos.days_held, 1, ">=", pos.days_held >= 1, "일",
                         "산 날이라 다음 거래일까지 기다립니다.")
        if not next_day.ok:
            return hold(next_day)
        return ExitResult((next_day,), "market", None, "산 다음 거래일이라 팝니다.")


class NewHigh:
    spec = MethodSpec(
        id="new_high", name="신고가 돌파", timeframe="daily", family="trend", holds_overnight=True,
        params=(
            ParamSpec("n", "가장 높은 가격을 볼 날 수", "int", 20, 10, 120, 1,
                      "이 기간의 가장 높은 가격을 넘으면 삽니다.", "일"),
            ParamSpec("m", "가장 낮은 가격을 볼 날 수", "int", 10, 5, 60, 1,
                      "이 기간의 가장 낮은 가격 아래로 끝나면 팝니다.", "일"),
            ParamSpec("cap_pct", "더 줄 수 있는 폭", "float", 1.0, 0.05, 3, 0.05,
                      "넘는 가격보다 이만큼 높은 가격까지만 삽니다.", "%"),
        ),
        needs_bars=lambda p: max(p["n"], p["m"] + 1),
        once_per_day=True,
        summary="최근 며칠 중 가장 높은 가격을 넘으면 삽니다. 자주 이기지는 못해도, 이길 때 크게 버는 것을 노립니다.",
        how_buy="최근 며칠의 가장 높은 가격을 넘으면 사는 주문을 냅니다. 하루에 한 번만 삽니다.",
        how_sell="더 짧은 기간의 가장 낮은 가격 아래로 끝나면 지금 가격에 팝니다.",
        good_when="새 상승 흐름이 자주 생기는 종목에 맞습니다.",
        bad_when="오르내리기만 하는 종목에서는 꼭대기에서 사는 일이 많습니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        n = p["n"]
        line = x.highest(n, back=0)
        if line is None or x.lowest(p["m"]) is None:
            return no_entry(data_short(f"일봉이 {max(n, p['m'] + 1)}일보다 적어 최근 가격을 볼 수 없습니다."))
        found = Check("high_found", f"넘으면 사는 가격(최근 {n}일 최고가)", line, 0.0, ">", line > 0, money_unit(x.market),
                      "최근 가격 자료가 올바르지 않아 사지 않습니다.")
        if not found.ok:
            return no_entry(found)
        signal = EntrySignal("breakout", None, "price", line, p["cap_pct"], max(0.0, x.c() / line))
        return EntryResult((found,), signal, f"최근 {n}일의 가장 높은 가격({money(x.market, line)})을 넘으면 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        low = x.lowest(p["m"])
        if low is None:
            return hold(data_short(f"일봉이 {p['m'] + 1}일보다 적어 최근 가장 낮은 가격을 볼 수 없습니다."))
        close = x.c()
        fell = Check("below_low", f"어제 끝난 가격이 그 전 {p['m']}일 최저가 아래", close, low, "<", close < low,
                     money_unit(x.market),
                     f"어제 끝난 가격({money(x.market, close)})이 최근 최저가({money(x.market, low)}) 위라 기다립니다.")
        if not fell.ok:
            return hold(fell)
        return ExitResult((fell,), "market", None,
                          f"어제 끝난 가격이 최근 {p['m']}일의 가장 낮은 가격 아래로 내려가 팝니다.")


def _macd_rules(params: Mapping, bar_minutes: int) -> list[tuple[str, str]]:
    out = slow_above_fast(params, bar_minutes)
    if 0 < params["trend"] < 20:
        out.append(("trend", f"0(쓰지 않음) 또는 20 이상이어야 합니다. (입력값: {params['trend']})"))
    return out


class MacdTurn:
    spec = MethodSpec(
        id="macd_turn", name="MACD 전환", timeframe="daily", family="trend", holds_overnight=True,
        params=(
            ParamSpec("fast", "빠른 평균의 날 수", "int", 12, 5, 30, 1, "MACD를 만드는 빠른 평균입니다.", "일"),
            ParamSpec("slow", "느린 평균의 날 수", "int", 26, 15, 80, 1,
                      "MACD를 만드는 느린 평균입니다. 빠른 쪽보다 커야 합니다.", "일"),
            ParamSpec("signal", "MACD 평균선의 날 수", "int", 9, 3, 30, 1, "MACD를 다시 평균 낸 선의 기간입니다.", "일"),
            ParamSpec("trend", "큰 흐름을 보는 날 수", "int", 60, 0, 250, 10,
                      "이 기간의 평균보다 위에 있을 때만 삽니다. 0이면 보지 않고, 쓰려면 20 이상이어야 합니다.", "일"),
            _CHASE,
        ),
        needs_bars=lambda p: max(3 * (p["slow"] + p["signal"]) + 1, p["trend"]),
        once_per_day=True,
        check_params=_macd_rules,
        summary="빠른 평균과 느린 평균의 차이가 커지기 시작하는 순간을 찾습니다. 이 차이를 MACD라고 부릅니다.",
        how_buy="가격이 긴 평균선 위에 있을 때 MACD가 자기 평균선을 위로 넘으면, 어제 끝난 가격 근처에 사는 주문을 냅니다. "
                "하루에 한 번만 삽니다.",
        how_sell="MACD가 자기 평균선 아래로 내려오면 지금 가격에 팝니다.",
        good_when="이동평균 추세보다 빨리 사고팝니다. 긴 평균선 위에서만 사면 큰 하락장에서 사는 일을 줄일 수 있습니다.",
        bad_when="빨리 움직이는 만큼 틀리는 때도 더 많습니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        args = (p["fast"], p["slow"], p["signal"])
        now_pair, before = x.macd(*args), x.macd(*args, back=1)
        average = x.sma(p["trend"]) if p["trend"] > 0 else None
        if before is None or (p["trend"] > 0 and average is None):
            need = max(3 * (p["slow"] + p["signal"]) + 1, p["trend"])
            return no_entry(data_short(f"일봉이 {need}일보다 적어 MACD를 계산할 수 없습니다."))

        close = x.c()
        (line, mean), (line_before, mean_before) = now_pair, before
        checks = []
        if p["trend"] > 0:
            checks.append(Check("above_trend", f"어제 끝난 가격이 {p['trend']}일 평균 위", close, average, ">",
                                close > average, money_unit(x.market),
                                f"어제 끝난 가격({money(x.market, close)})이 {p['trend']}일 평균"
                                f"({money(x.market, average)}) 위에 있지 않습니다."))
        checks += [
            Check("was_not_above", "그 전날에는 MACD가 평균선 이하", line_before, mean_before, "<=",
                  line_before <= mean_before, "", "MACD가 이미 평균선 위에 있었습니다. 막 넘어선 날에만 삽니다."),
            Check("above_signal", "MACD가 평균선 위", line, mean, ">", line > mean, "",
                  f"MACD({line:.2f})가 평균선({mean:.2f}) 위로 올라오지 않았습니다."),
        ]
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        strength = max(0.0, (line - mean) / close) if close > 0 else 0.0
        return EntryResult(tuple(checks), _near_open(close, p, strength),
                           "MACD가 평균선을 위로 넘어 어제 끝난 가격 근처에서 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        pair = x.macd(p["fast"], p["slow"], p["signal"])
        if pair is None:
            return hold(data_short(f"일봉이 {3 * (p['slow'] + p['signal'])}일보다 적어 MACD를 계산할 수 없습니다."))
        line, mean = pair
        fell = Check("below_signal", "MACD가 평균선 아래", line, mean, "<", line < mean, "",
                     f"MACD({line:.2f})가 아직 평균선({mean:.2f}) 아래로 내려오지 않아 기다립니다.")
        if not fell.ok:
            return hold(fell)
        return ExitResult((fell,), "market", None, "MACD가 평균선 아래로 내려와 팝니다.")
