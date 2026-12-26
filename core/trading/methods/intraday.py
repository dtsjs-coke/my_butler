"""장중 기법 4개 (설계 5.1장): 볼린저밴드 되돌림, 시초가 범위 돌파, 거래량 동반 돌파, 추세 눌림목.

모두 판단 봉을 봅니다. 앞 조건이 틀려도 뒤 조건까지 계산해 검사 목록에 넣습니다(화면이 전부 보여 줍니다).
"""
from __future__ import annotations

from typing import Mapping

from core.trading.fills import breakeven_price
from core.trading.indicators import SymbolCtx
from core.trading.methods.base import (MethodSpec, ParamSpec, data_short, hold, no_entry, slow_above_fast)
from core.trading.models import (Check, Cost, EntryResult, EntrySignal, ExitResult, LastExit, MarketDay, Position,
                                 money, money_unit)

_RISING_LOOKBACK = 5        # 추세 눌림목: 빠른 평균선이 오르는지 볼 때 몇 봉 전과 견주는지
_STRENGTH_VOLUMES = 20      # 시초가 범위 돌파: 세기를 잴 때 쓰는 평균 거래량의 봉 수


class BollingerReversion:
    spec = MethodSpec(
        id="bollinger_reversion", name="볼린저밴드 되돌림", timeframe="intraday", family="reversal",
        holds_overnight=False,
        params=(
            ParamSpec("n", "평균을 낼 봉 수", "int", 20, 5, 100, 1, "이만큼의 봉으로 평균선과 띠를 그립니다.", "개"),
            ParamSpec("k", "띠의 폭(배수)", "float", 2.0, 0.5, 4, 0.1,
                      "평소 흔들리는 폭의 몇 배로 띠를 그릴지 정합니다. 클수록 덜 삽니다.", "배"),
            ParamSpec("no_loss_take_profit", "본전보다 싸게 익절하지 않기", "bool", True,
                      help="팔 가격이 수수료를 포함한 본전보다 낮으면 본전으로 올립니다. 손절은 막지 않습니다."),
        ),
        needs_bars=lambda p: p["n"] + 1,
        summary="최근 가격의 평균선 위아래로 평소 흔들리는 폭만큼 띠를 그립니다. 가격이 아래 띠 밖으로 나갔다가 "
                "다시 안으로 들어오면 삽니다.",
        how_buy="바로 앞 봉이 아래 띠 밖이었고 지금 봉이 띠 안으로 돌아오면, 지금 가격에 사는 주문을 냅니다.",
        how_sell="가운데 평균선 가격에 파는 주문을 걸어 둡니다.",
        good_when="떨어지다가 되돌아오는 일이 잦은 종목에 맞습니다. 떨어지는 중간이 아니라 되돌아온 것을 보고 삽니다.",
        bad_when="띠를 따라 계속 내려가는 장에서는 여러 번 손절할 수 있습니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        n, k = p["n"], p["k"]
        close, before = x.c(), x.c(1)
        mid, sd, mid_before, sd_before = x.sma(n), x.std(n), x.sma(n, 1), x.std(n, 1)
        if before is None or mid_before is None:
            return no_entry(data_short(f"봉이 {n + 1}개보다 적어 띠를 그릴 수 없습니다."))

        unit = money_unit(x.market)
        low, low_before = mid - k * sd, mid_before - k * sd_before
        was_out = Check("was_below_band", "바로 앞 봉이 아래 띠 밖에 있었음", before, low_before, "<", before < low_before, unit,
                        f"바로 앞 봉의 가격({money(x.market, before)})이 아래 띠({money(x.market, low_before)}) 밖으로 "
                        "나간 적이 없습니다.")
        back = Check("back_inside_band", "현재가가 아래 띠 안으로 돌아옴", close, low, ">=", close >= low, unit,
                     f"현재가({money(x.market, close)})가 아직 아래 띠({money(x.market, low)}) 밖에 있습니다.")
        checks = (was_out, back)
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        strength = max(0.0, (mid - close) / close) if close > 0 else 0.0
        return EntryResult(checks, EntrySignal("limit", close, strength=strength),
                           "아래 띠 밖으로 나갔다가 다시 안으로 들어와 지금 가격에 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        mid = x.sma(p["n"])
        if mid is None:
            return hold(data_short(f"봉이 {p['n']}개보다 적어 가운데 평균선을 계산할 수 없습니다."))
        price, how = mid, f"가운데 평균선({money(x.market, mid)})에 팝니다."
        if p["no_loss_take_profit"]:
            floor = breakeven_price(pos.entry_price, cost)
            if price < floor:
                price, how = floor, f"가운데 평균선({money(x.market, mid)})이 본전보다 낮아 본전에 팝니다."
        return ExitResult((), "limit", price, how)


def _opening_rules(params: Mapping, bar_minutes: int) -> list[tuple[str, str]]:
    out = []
    span, until = params["range_min"], params["until_min"]
    if span < bar_minutes or span % bar_minutes:
        out.append(("range_min", f"판단 봉({bar_minutes}분)의 배수여야 합니다. (입력값: {span})"))
    if until <= span:
        out.append(("until_min", f"처음 범위를 재는 시간({span}분)보다 커야 합니다. (입력값: {until})"))
    return out


class OpeningRange:
    spec = MethodSpec(
        id="opening_range", name="시초가 범위 돌파", timeframe="intraday", family="trend", holds_overnight=False,
        params=(
            ParamSpec("range_min", "처음 범위를 재는 시간", "int", 30, 5, 60, 5,
                      "장이 열린 뒤 이 시간 동안의 가장 높은 가격과 낮은 가격을 기억합니다. 판단 봉 길이의 배수여야 합니다.", "분"),
            ParamSpec("buffer_pct", "높은 가격을 얼마나 넘어야 살지", "float", 0.05, 0, 1, 0.01,
                      "처음 범위의 높은 가격보다 이만큼 위를 넘어야 삽니다.", "%"),
            ParamSpec("cap_pct", "더 줄 수 있는 폭", "float", 0.2, 0.05, 2, 0.05,
                      "넘는 가격보다 이만큼 높은 가격까지만 삽니다.", "%"),
            ParamSpec("until_min", "살 수 있는 마지막 시간", "int", 120, 5, 330, 5,
                      "장이 열린 뒤 이 시간이 지나면 사지 않습니다. 처음 범위를 재는 시간보다 커야 합니다.", "분"),
        ),
        needs_bars=lambda p: 1,
        once_per_day=True,
        check_params=_opening_rules,
        summary="장이 열린 뒤 처음 몇 분의 가장 높은 가격과 낮은 가격을 기억합니다. 그 높은 가격을 넘으면 그날 힘이 "
                "위로 쏠렸다고 보고 삽니다.",
        how_buy="처음 범위가 정해진 뒤 정한 시간 안에, 가격이 범위의 높은 가격을 넘으면 사는 주문을 냅니다. "
                "이미 넘어가 있으면 뒤쫓아 사지 않습니다. 하루에 한 번만 삽니다.",
        how_sell="처음 범위의 낮은 가격까지 내려오면 틀렸다고 보고 팝니다.",
        good_when="큰 소식이 있어 한 방향으로 가는 날에 맞습니다.",
        bad_when="넘는 척하다가 돌아오는 날이 많아 자주 작은 손해가 납니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        if x.session_bars() == 0:
            return no_entry(data_short("오늘 장 시작부터의 봉이 아직 없어 처음 범위를 잴 수 없습니다."))
        span, until = p["range_min"], p["until_min"]
        passed = (now - day.open_ts) / 60
        checks = [
            Check("range_done", "처음 범위가 정해짐(지난 시간)", passed, span, ">=", passed >= span, "분",
                  f"아직 처음 범위를 재는 중입니다(장이 열린 지 {passed:.0f}분, {span}분이 지나야 합니다)."),
            Check("in_time", "살 수 있는 시간 안(지난 시간)", passed, until, "<=", passed <= until, "분",
                  f"장이 열린 지 {passed:.0f}분이라 살 수 있는 시간({until}분)이 지났습니다."),
        ]
        found = x.session_range(span, now)
        if found is None:                       # 범위가 아직 정해지지 않아 넘는 가격을 말할 수 없음
            return no_entry(*checks)

        high, low = found
        close = x.c()
        line = high * (1.0 + p["buffer_pct"] / 100.0)
        checks.append(Check("not_past_line", "현재가가 아직 넘는 가격 이하", close, line, "<=", close <= line, money_unit(x.market),
                            f"현재가({money(x.market, close)})가 이미 넘는 가격({money(x.market, line)})을 지나가서 "
                            "뒤쫓아 사지 않습니다."))
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        average = x.avg_volume(_STRENGTH_VOLUMES)
        strength = x.v() / average if average else 0.0
        signal = EntrySignal("breakout", None, "price", line, p["cap_pct"], strength, low)
        return EntryResult(tuple(checks), signal,
                           f"처음 {span}분의 가장 높은 가격({money(x.market, high)})을 넘으면 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        return ExitResult((), "hold", None, "처음 범위의 낮은 가격까지 내려오면 팝니다.")


class VolumeBreakout:
    spec = MethodSpec(
        id="volume_breakout", name="거래량 동반 돌파", timeframe="intraday", family="trend", holds_overnight=False,
        params=(
            ParamSpec("n", "가장 높은 가격을 볼 봉 수", "int", 20, 5, 100, 1,
                      "지금 봉을 빼고 이만큼의 봉에서 가장 높은 가격을 찾습니다.", "개"),
            ParamSpec("mult", "거래량이 평소의 몇 배여야 할지", "float", 2.0, 1, 10, 0.1,
                      "지금 봉의 거래량이 평균의 이 배수 이상이어야 삽니다.", "배"),
            ParamSpec("m", "가장 낮은 가격을 볼 봉 수", "int", 10, 3, 100, 1,
                      "이만큼의 봉에서 가장 낮은 가격보다 내려가면 팝니다.", "개"),
            ParamSpec("chase_pct", "더 줄 수 있는 폭", "float", 0.1, 0, 1, 0.05,
                      "지금 가격보다 이만큼 높은 가격까지 받아들입니다.", "%"),
        ),
        needs_bars=lambda p: max(p["n"], p["m"]) + 1,
        summary="최근 가장 높았던 가격을 넘는데 거래량도 평소보다 크게 늘었을 때 삽니다. 사는 사람이 많이 붙은 "
                "상승만 고르려는 방법입니다.",
        how_buy="현재가가 최근 가장 높은 가격을 넘고 거래량이 충분히 늘면, 지금 가격 근처에 사는 주문을 냅니다.",
        how_sell="최근 가장 낮은 가격 아래로 내려가면 지금 가격에 팝니다.",
        good_when="강한 상승이 이어지는 날에 맞습니다.",
        bad_when="장 시작과 끝에는 원래 거래량이 많아 잘못 사기 쉽습니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        n = p["n"]
        high, average = x.highest(n), x.avg_volume(n)
        if high is None or x.lowest(p["m"]) is None:
            return no_entry(data_short(f"봉이 {max(n, p['m']) + 1}개보다 적어 최근 가격을 볼 수 없습니다."))

        close, volume = x.c(), x.v()
        need = average * p["mult"]
        above = Check("above_high", f"현재가가 최근 {n}개 봉의 최고가를 넘음", close, high, ">", close > high,
                      money_unit(x.market),
                      f"현재가({money(x.market, close)})가 최근 최고가({money(x.market, high)})를 넘지 않습니다.")
        busy = Check("volume_up", "거래량이 평소보다 늘어남", volume, need, ">=", volume >= need and volume > 0, "주",
                     f"거래량({volume:,.0f}주)이 아직 적습니다({need:,.0f}주 이상이어야 합니다).")
        checks = (above, busy)
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        strength = volume / average if average > 0 else 0.0
        price = close * (1.0 + p["chase_pct"] / 100.0)
        return EntryResult(checks, EntrySignal("limit", price, strength=strength),
                           "거래량이 늘면서 최근 최고가를 넘어 지금 가격 근처에서 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        low = x.lowest(p["m"])
        if low is None:
            return hold(data_short(f"봉이 {p['m'] + 1}개보다 적어 최근 가장 낮은 가격을 볼 수 없습니다."))
        close = x.c()
        fell = Check("below_low", f"현재가가 최근 {p['m']}개 봉의 최저가 아래", close, low, "<", close < low,
                     money_unit(x.market),
                     f"현재가({money(x.market, close)})가 최근 최저가({money(x.market, low)}) 위라 기다립니다.")
        if not fell.ok:
            return hold(fell)
        return ExitResult((fell,), "market", None,
                          f"현재가({money(x.market, close)})가 최근 최저가({money(x.market, low)}) 아래로 내려가 팝니다.")


class TrendPullback:
    spec = MethodSpec(
        id="trend_pullback", name="추세 눌림목", timeframe="intraday", family="trend", holds_overnight=False,
        params=(
            ParamSpec("fast", "빠른 평균선의 봉 수", "int", 20, 5, 60, 1, "짧은 흐름을 보는 평균선입니다.", "개"),
            ParamSpec("slow", "느린 평균선의 봉 수", "int", 60, 20, 200, 1,
                      "긴 흐름을 보는 평균선입니다. 빠른 쪽보다 커야 합니다.", "개"),
            ParamSpec("touch_pct", "빠른 평균선에 얼마나 가까워야 할지", "float", 0.1, 0, 1, 0.05,
                      "가격이 빠른 평균선의 이만큼 위까지 내려오면 눌렸다고 봅니다.", "%"),
        ),
        needs_bars=lambda p: max(3 * p["slow"], 3 * p["fast"] + _RISING_LOOKBACK),
        check_params=slow_above_fast,
        summary="오르는 흐름 안에서 잠깐 쉬어 갈 때 삽니다. 빠른 평균선이 느린 평균선 위에 있는지로 흐름을 봅니다.",
        how_buy="빠른 평균선이 느린 평균선 위에서 오르고 있고, 가격이 VWAP보다 높을 때만 봅니다. 가격이 빠른 평균선까지 "
                "내려왔다가 다시 오른 봉으로 끝나면, 지금 가격에 사는 주문을 냅니다.",
        how_sell="느린 평균선 아래로 내려가면 흐름이 끝났다고 보고 팝니다.",
        good_when="꾸준히 오르는 날에 맞습니다.",
        bad_when="방향 없이 흔들리는 날에는 자주 틀립니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        fast, slow = x.ema(p["fast"]), x.ema(p["slow"])
        earlier, vwap = x.ema(p["fast"], _RISING_LOOKBACK), x.vwap()
        if fast is None or slow is None or earlier is None:
            need = max(3 * p["slow"], 3 * p["fast"] + _RISING_LOOKBACK)
            return no_entry(data_short(f"봉이 {need}개보다 적어 평균선을 계산할 수 없습니다."))
        if vwap is None:
            return no_entry(data_short("오늘 장 시작부터의 봉이 아직 없어 VWAP을 계산할 수 없습니다."))

        close, opened, low = x.c(), x.o(), x.l()
        unit = money_unit(x.market)

        def shown(value: float) -> str:
            return money(x.market, value)

        touch = fast * (1.0 + p["touch_pct"] / 100.0)
        checks = (
            Check("fast_above_slow", "빠른 평균선이 느린 평균선 위", fast, slow, ">", fast > slow, unit,
                  f"빠른 평균선({shown(fast)})이 느린 평균선({shown(slow)}) 위에 있지 않습니다."),
            Check("fast_rising", "빠른 평균선이 오르는 중", fast, earlier, ">", fast > earlier, unit,
                  f"빠른 평균선({shown(fast)})이 {_RISING_LOOKBACK}봉 전({shown(earlier)})보다 높지 않습니다."),
            Check("above_vwap", "현재가가 VWAP 위", close, vwap, ">", close > vwap, unit,
                  f"현재가({shown(close)})가 VWAP({shown(vwap)})보다 높지 않습니다."),
            Check("touched_fast", "이번 봉이 빠른 평균선까지 내려옴", low, touch, "<=", low <= touch, unit,
                  f"이번 봉의 낮은 가격({shown(low)})이 빠른 평균선 근처({shown(touch)})까지 내려오지 않았습니다."),
            Check("back_above_fast", "현재가가 빠른 평균선 이상", close, fast, ">=", close >= fast, unit,
                  f"현재가({shown(close)})가 빠른 평균선({shown(fast)}) 아래에 있습니다."),
            Check("up_bar", "이번 봉이 오른 봉", close, opened, ">", close > opened, unit,
                  f"이번 봉은 시작 가격({shown(opened)})보다 높게 끝나지 않았습니다."),
        )
        if not all(check.ok for check in checks):
            return no_entry(*checks)
        strength = max(0.0, (fast - slow) / slow) if slow > 0 else 0.0
        return EntryResult(checks, EntrySignal("limit", close, strength=strength),
                           "오르는 흐름에서 잠깐 내려왔다가 다시 올라 지금 가격에 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        slow = x.ema(p["slow"])
        if slow is None:
            return hold(data_short(f"봉이 {3 * p['slow']}개보다 적어 느린 평균선을 계산할 수 없습니다."))
        close = x.c()
        broke = Check("below_slow", "현재가가 느린 평균선 아래", close, slow, "<", close < slow, money_unit(x.market),
                      f"현재가({money(x.market, close)})가 느린 평균선({money(x.market, slow)}) 위라 기다립니다.")
        if not broke.ok:
            return hold(broke)
        return ExitResult((broke,), "market", None,
                          f"현재가({money(x.market, close)})가 느린 평균선({money(x.market, slow)}) 아래로 내려가 팝니다.")
