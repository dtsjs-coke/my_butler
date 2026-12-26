"""사팔사팔 (설계 5.1장). 산 가격에서 오르면 팔고, 판 가격에서 내리면 다시 사기를 되풀이합니다."""
from __future__ import annotations

from typing import Mapping

from core.trading.indicators import SymbolCtx
from core.trading.methods.base import MethodSpec, ParamSpec, data_short, no_entry
from core.trading.models import (Check, Cost, EntryResult, EntrySignal, ExitResult, LastExit, MarketDay, Position,
                                 money, money_unit)


class SwingRepeat:
    spec = MethodSpec(
        id="swing_repeat", name="사팔사팔", timeframe="intraday", family="reversal", holds_overnight=True,
        params=(
            ParamSpec("up_pct", "산 가격보다 얼마나 오르면 팔지", "float", 5.0, 0.5, 100, 0.5,
                      "산 가격보다 이만큼 높은 가격에 모두 팝니다.", "%"),
            ParamSpec("down_pct", "판 가격보다 얼마나 내리면 다시 살지", "float", 5.0, 0.5, 50, 0.5,
                      "판 가격보다 이만큼 낮은 가격에 다시 삽니다.", "%"),
            ParamSpec("wait_days", "다시 살 때까지 기다릴 날", "int", 0, 0, 250, 1,
                      "판 뒤 이만큼의 거래일이 지나면 지금 가격에 다시 삽니다. 0이면 계속 기다립니다.", "일"),
            ParamSpec("chase_up_pct", "계속 오르면 따라 살 폭", "float", 0.0, 0, 100, 0.5,
                      "판 가격보다 이만큼 오르면 포기하고 지금 가격에 다시 삽니다. 0이면 따라 사지 않습니다.", "%"),
            ParamSpec("chase_pct", "바로 살 때 더 줄 수 있는 폭", "float", 0.1, 0, 1, 0.05,
                      "지금 가격에 살 때 이만큼 높은 가격까지 받아들입니다.", "%"),
        ),
        needs_bars=lambda p: 1,
        summary="산 가격보다 정한 비율만큼 오르면 팔고, 판 가격보다 정한 비율만큼 내리면 다시 삽니다. 이 일을 되풀이합니다.",
        how_buy="처음에는 바로 삽니다. 한 번 판 뒤에는 판 가격보다 정한 비율만큼 낮은 가격에 사는 주문을 걸어 둡니다.",
        how_sell="산 가격보다 정한 비율만큼 높은 가격에 모두 파는 주문을 걸어 둡니다.",
        good_when="오르내림이 잦은 종목에 맞습니다.",
        bad_when="판 뒤에 계속 오르면 다시 사지 못해 그냥 들고 있는 것보다 덜 벌 수 있습니다. "
                 "산 뒤에 계속 내리면 손절할 때까지 기다리게 됩니다.",
    )

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult:
        close = x.c()
        if close is None:
            return no_entry(data_short("가격 자료가 아직 없습니다."))
        unit = money_unit(x.market)
        buy_now = EntrySignal("limit", close * (1.0 + p["chase_pct"] / 100.0))

        if last is None or last.method_id != self.spec.id:
            first = Check("first_buy", "이 기법으로 아직 판 적이 없음", None, None, "==", True)
            return EntryResult((first,), buy_now, "처음 사는 것이라 지금 가격 근처에서 바로 삽니다.")

        sold = money(x.market, last.price)
        checks = []
        if p["wait_days"] > 0:
            waited = Check("waited_days", "판 뒤 지난 거래일", last.days_ago, p["wait_days"], ">=",
                           last.days_ago >= p["wait_days"], "일")
            checks.append(waited)
            if waited.ok:
                return EntryResult(tuple(checks), buy_now,
                                   f"판 뒤 거래일로 {last.days_ago}일이 지나 지금 가격 근처에서 다시 삽니다.")
        if p["chase_up_pct"] > 0:
            line = last.price * (1.0 + p["chase_up_pct"] / 100.0)
            ran_up = Check("ran_up", "판 가격보다 많이 오름", close, line, ">=", close >= line, unit)
            checks.append(ran_up)
            if ran_up.ok:
                return EntryResult(tuple(checks), buy_now,
                                   f"판 가격({sold})보다 {p['chase_up_pct']:g}% 넘게 올라 지금 가격 근처에서 다시 삽니다.")
        price = last.price * (1.0 - p["down_pct"] / 100.0)
        return EntryResult(tuple(checks), EntrySignal("limit", price),
                           f"판 가격({sold})보다 {p['down_pct']:g}% 낮은 가격에 다시 삽니다.")

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult:
        price = pos.entry_price * (1.0 + p["up_pct"] / 100.0)
        return ExitResult((), "limit", price,
                          f"산 가격({money(x.market, pos.entry_price)})보다 {p['up_pct']:g}% 높은 가격에 팝니다.")
