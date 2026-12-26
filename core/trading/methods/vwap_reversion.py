"""VWAP 되돌림 (설계 5.1장). 새 기법을 만들 때의 본보기입니다.

살 때: 종가 < VWAP → 지정가 VWAP×(1−N%). 띠 사용이면 VWAP−σ×표준편차.
팔 때: 종가 ≥ VWAP → 지정가 VWAP×(1+M%). 띠 사용이면 VWAP+σ×표준편차.
"""
from __future__ import annotations

from typing import Mapping

from core.trading.fills import breakeven_price
from core.trading.indicators import SymbolCtx
from core.trading.methods.base import MethodSpec, ParamSpec, data_short, hold, no_entry
from core.trading.models import (Check, Cost, EntryResult, EntrySignal, ExitResult, LastExit, MarketDay, Position,
                                 money, money_unit)

_NO_VWAP = "오늘 장 시작부터의 봉이 아직 없어 VWAP을 계산할 수 없습니다."


class VwapReversion:
    spec = MethodSpec(
        id="vwap_reversion", name="VWAP 되돌림", timeframe="intraday", family="reversal", holds_overnight=False,
        params=(
            ParamSpec("n_pct", "얼마나 싸질 때 살지(N)", "float", 1.0, 0.05, 20, 0.05,
                      "VWAP보다 이만큼 낮은 가격에 삽니다.", "%"),
            ParamSpec("m_pct", "평균보다 얼마나 위에서 팔지(M)", "float", 1.0, 0, 20, 0.05,
                      "VWAP보다 이만큼 높은 가격에 팝니다.", "%"),
            ParamSpec("use_band", "흔들리는 폭으로 가격 정하기", "bool", False,
                      help="켜면 N·M 대신 오늘 가격이 흔들린 폭(표준편차)으로 살 가격과 팔 가격을 정합니다."),
            ParamSpec("sigma", "흔들리는 폭의 배수(σ)", "float", 2.0, 0.1, 5, 0.1,
                      "흔들리는 폭으로 가격을 정할 때만 씁니다. 클수록 더 싸질 때 사고 더 비쌀 때 팝니다.", "배"),
            ParamSpec("no_loss_take_profit", "본전보다 싸게 익절하지 않기", "bool", True,
                      help="팔 가격이 수수료를 포함한 본전보다 낮으면 본전으로 올립니다. 손절은 막지 않습니다."),
        ),
        needs_bars=lambda p: 1,
        summary="VWAP은 오늘 거래된 가격의 평균인데, 많이 거래된 가격을 더 크게 칩니다. 가격이 이 평균보다 일정 비율 아래로 "
                "내려오면 사 두고, 평균 근처로 돌아오면 팝니다.",
        how_buy="현재가가 VWAP보다 낮으면, VWAP보다 N% 낮은 가격에 사는 주문을 걸어 둡니다.",
        how_sell="산 뒤에 현재가가 VWAP 이상으로 돌아오면, VWAP보다 M% 높은 가격에 파는 주문을 걸어 둡니다.",
        good_when="크게 한쪽으로 움직이지 않고 오르내리는 날에 맞습니다.",
        bad_when="하루 종일 내리는 날에는 떨어지는 도중에 사게 되므로 약합니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        close, vwap, sd = x.c(), x.vwap(), x.vwap_sd()
        if close is None or vwap is None:
            return no_entry(data_short(_NO_VWAP))

        shown, average = money(x.market, close), money(x.market, vwap)
        below = Check("price_below_vwap", "현재가가 VWAP 아래", close, vwap, "<", close < vwap, money_unit(x.market),
                      f"현재가({shown})가 VWAP({average})보다 낮지 않습니다.")
        if not below.ok:
            return no_entry(below)

        if p["use_band"]:
            price = vwap - p["sigma"] * sd
            how = f"VWAP({average})에서 흔들리는 폭의 {p['sigma']:g}배만큼 낮은 가격에 삽니다."
        else:
            price = vwap * (1.0 - p["n_pct"] / 100.0)
            how = f"VWAP({average})보다 {p['n_pct']:g}% 낮은 가격에 삽니다."
        positive = Check("price_positive", "살 가격이 0보다 큼", price, 0.0, ">", price > 0, money_unit(x.market),
                         "가격이 너무 크게 흔들려 살 가격을 정할 수 없습니다.")
        if not positive.ok:
            return no_entry(below, positive)
        return EntryResult((below, positive), EntrySignal("limit", price, strength=(vwap - close) / vwap), how)

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        close, vwap, sd = x.c(), x.vwap(), x.vwap_sd()
        if close is None or vwap is None:
            return hold(data_short(_NO_VWAP))

        shown, average = money(x.market, close), money(x.market, vwap)
        above = Check("price_above_vwap", "현재가가 VWAP 이상", close, vwap, ">=", close >= vwap, money_unit(x.market),
                      f"현재가({shown})가 아직 VWAP({average})보다 낮아 기다립니다.")
        if not above.ok:
            return hold(above)

        if p["use_band"]:
            price = vwap + p["sigma"] * sd
            how = f"VWAP({average})에서 흔들리는 폭의 {p['sigma']:g}배만큼 높은 가격에 팝니다."
        else:
            price = vwap * (1.0 + p["m_pct"] / 100.0)
            how = f"VWAP({average})보다 {p['m_pct']:g}% 높은 가격에 팝니다."
        if p["no_loss_take_profit"]:
            floor = breakeven_price(pos.entry_price, cost)
            if price < floor:
                price, how = floor, f"VWAP({average}) 기준 가격이 본전보다 낮아 본전에 팝니다."
        return ExitResult((above,), "limit", price, how)
