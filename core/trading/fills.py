"""체결 규칙: 걸린 주문과 봉 하나로 무엇이 체결됐는지 정합니다 (설계 7.1장). 가상과 기법 시험이 함께 씁니다.

봉 안에서 일어난 순서는 알 수 없으므로 항상 나에게 불리한 쪽으로 봅니다.
1. 거래량이 0인 봉은 아무것도 체결하지 않습니다.
2. 시장가로 팔기: 시가.
3. 보유 중: 손절이 먼저, 그다음 지정가 매도. 시가가 이미 넘어섰으면 시가에 체결합니다.
4. 사기: 지정가 또는 돌파. 산 봉에서도 저가가 손절가에 닿았으면 손절합니다(산 봉의 익절은 인정하지 않음).
5. 판 봉에서 다시 사지 않습니다.
미끄러짐은 모든 체결가에 불리하게 줍니다. 부분 체결은 흉내 내지 않습니다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Iterable, Mapping

from core.trading.models import (STOP_CODES, AccountState, Bar, Cost, LastExit, MarketDay, PendingOrder, Position,
                                 round_price)

STOP_REASONS = {
    "STOP_LOSS": "정한 손절 폭만큼 내려 팔았습니다.",
    "METHOD_STOP": "산 기법이 정한 손절선에 닿아 팔았습니다.",
    "TRAILING_STOP": "가장 높았던 가격에서 정한 폭만큼 내려 팔았습니다.",
}
# 정한 가격과 다른 값에 체결된 까닭
_BELOW_STOP = " 가격이 손절선을 한 번에 지나쳐 그보다 낮은 가격에 팔렸습니다."
_ABOVE_LIMIT = " 그때 가격이 더 높아 그 가격에 팔았습니다."
_BELOW_LIMIT = " 그때 가격이 더 낮아 그 가격에 샀습니다."


@dataclass(frozen=True)
class Fill:
    ts: int                     # 체결된 봉의 시작 시각
    symbol: str
    side: str
    qty: float
    price: float                # 미끄러짐까지 반영한 가격
    fee: float
    tax: float
    method_id: str
    reason_code: str
    reason: str
    ref: str                    # 장부에서 같은 체결을 두 번 적지 않게 하는 고유 이름
    order_id: str | None        # 체결된 PendingOrder.local_id. 손절처럼 걸린 주문이 없으면 None
    method_stop: float | None = None
    stop_price: float | None = None     # 매수: 산 순간 정해진 손절가
    stop_code: str | None = None


# ---------------------------------------------------------------- 비용 계산
def buy_cost(qty: float, price: float, cost: Cost) -> float:
    """이 가격의 주문이 체결될 때 가장 많이 나갈 돈(미끄러짐·수수료 포함)."""
    return qty * price * (1.0 + cost.slippage_side_pct / 100.0) * (1.0 + cost.fee_buy_pct / 100.0)


def breakeven_price(entry_price: float, cost: Cost) -> float:
    """수수료와 세금을 내고도 손해가 아닌 가장 낮은 매도 가격. 가격 단위로 맞춘 뒤에도 본전 아래가 되지 않게 올림합니다."""
    raw = entry_price * (1.0 + cost.fee_buy_pct / 100.0) / (1.0 - (cost.fee_sell_pct + cost.tax_sell_pct) / 100.0)
    scale = 100 if raw >= 1 else 10_000
    return math.ceil(raw * scale - 1e-7) / scale


def _sell(bar: Bar, pos: Position, raw: float, cost: Cost, code: str, reason: str, order: PendingOrder | None) -> Fill:
    price = round(raw * (1.0 - cost.slippage_side_pct / 100.0), 6)
    amount = price * pos.qty
    ref = f"{order.local_id}:{pos.qty:g}" if order else f"s_{pos.entry_ts}_{pos.symbol}:{pos.qty:g}"
    return Fill(bar.t, pos.symbol, "SELL", pos.qty, price, round(amount * cost.fee_sell_pct / 100.0, 6),
                round(amount * cost.tax_sell_pct / 100.0, 6), pos.method_id, code, reason, ref,
                order.local_id if order else None)


# ---------------------------------------------------------------- 종목 하나, 봉 하나
def step_symbol(bar: Bar, pos: Position | None, orders: Iterable[PendingOrder], day_open: float | None,
                cost: Cost, market: str) -> list[Fill]:
    """이 봉에서 일어난 체결. 손절가는 pos.stop_price(마지막 판단에서 정한 값)를 씁니다.

    day_open 은 그날 첫 봉의 시가입니다. 모르면 None 이고, '오늘 시가 + 값' 돌파 주문은 체결하지 않습니다.
    """
    if bar.v <= 0:
        return []
    if pos is not None:
        fill = _step_holding(bar, pos, [o for o in orders if o.side == "SELL"], cost)
        return [fill] if fill else []
    for order in orders:
        if order.side == "BUY":
            raw = _buy_price(bar, order, day_open, cost)
            fills = _fill_buy(bar, order, raw, cost, market) if raw is not None else []
            if fills:
                return fills
    return []


def _step_holding(bar: Bar, pos: Position, sells: list[PendingOrder], cost: Cost) -> Fill | None:
    for order in sells:
        if order.kind == "market":
            return _sell(bar, pos, bar.o, cost, order.reason_code, order.reason, order)
    if pos.stop_price is not None and bar.l <= pos.stop_price:
        code = pos.stop_code or "STOP_LOSS"
        reason = STOP_REASONS[code] + (_BELOW_STOP if bar.o < pos.stop_price else "")
        return _sell(bar, pos, min(bar.o, pos.stop_price), cost, code, reason, None)
    for order in sells:
        if bar.o >= order.price:
            reason = order.reason + (_ABOVE_LIMIT if bar.o > order.price else "")
            return _sell(bar, pos, bar.o, cost, order.reason_code, reason, order)
        if bar.h >= order.price * (1.0 + cost.limit_fill_buffer_pct / 100.0):
            return _sell(bar, pos, order.price, cost, order.reason_code, order.reason, order)
    return None


def _buy_price(bar: Bar, order: PendingOrder, day_open: float | None, cost: Cost) -> float | None:
    """체결된 가격(미끄러짐 전). 체결되지 않았으면 None."""
    if order.kind == "limit":
        if bar.o <= order.price:
            return bar.o
        return order.price if bar.l <= order.price * (1.0 - cost.limit_fill_buffer_pct / 100.0) else None

    # 돌파: 기준가 이상으로 오르면 상한 지정가로 삽니다
    trigger = order.trigger
    if order.trigger_base == "session_open":
        if day_open is None:
            return None
        trigger += day_open
    cap = order.price if order.price is not None else trigger * (1.0 + order.cap_pct / 100.0)
    if bar.h < trigger:
        return None
    if bar.o <= cap:
        return max(bar.o, trigger)
    return cap if bar.l <= cap else None


def _fill_buy(bar: Bar, order: PendingOrder, raw: float, cost: Cost, market: str) -> list[Fill]:
    # 6자리 아래는 버립니다. 올리면 주문할 때 잡아 둔 돈을 아주 조금 넘을 수 있습니다(1e-4 는 소수 계산 오차 몫)
    price = math.floor(raw * (1.0 + cost.slippage_side_pct / 100.0) * 1e6 + 1e-4) / 1e6
    unit = price * (1.0 + cost.fee_buy_pct / 100.0)
    qty = order.qty
    if qty * unit > order.budget * (1.0 + 1e-6):    # 그날 시가를 모르고 낸 돌파 주문이 어림보다 비싸진 경우
        qty = math.floor(order.budget / unit)
    if qty < 1:
        return []

    lines = [] if order.stop_pct is None else [(price * (1.0 - order.stop_pct / 100.0), "STOP_LOSS")]
    if order.method_stop is not None:
        lines.append((order.method_stop, "METHOD_STOP"))
    stop, code = max(lines) if lines else (None, None)
    if stop is not None:
        stop = round_price(market, stop, "SELL")
    reason = order.reason + (_BELOW_LIMIT if order.kind == "limit" and raw < order.price else "")
    buy = Fill(bar.t, order.symbol, "BUY", qty, price, round(price * qty * cost.fee_buy_pct / 100.0, 6), 0.0,
               order.method_id, order.reason_code, reason, f"{order.local_id}:{qty:g}", order.local_id,
               order.method_stop, stop, code)
    if stop is None or bar.l > stop:
        return [buy]
    bought = _new_position(buy, "", bar)
    return [buy, _sell(bar, bought, min(raw, stop), cost, code, STOP_REASONS[code], None)]


def _new_position(fill: Fill, day: str, bar: Bar) -> Position:
    # 산 봉의 고가는 사기 전에 나온 값일 수 있어, 산 뒤가 확실한 종가까지만 최고가로 칩니다
    return Position(fill.symbol, fill.qty, fill.price, fill.ts, day, fill.method_id, fill.method_stop,
                    high_since_entry=max(fill.price, bar.c), cost_buy=fill.fee,
                    stop_price=fill.stop_price, stop_code=fill.stop_code, last_price=bar.c)


# ---------------------------------------------------------------- 계좌 하나, 봉 한 묶음
def step_account(state: AccountState, bars: Mapping[str, Bar], day: MarketDay, day_opens: Mapping[str, float],
                 cost: Cost) -> tuple[AccountState, list[Fill]]:
    """같은 시각의 봉들을 계좌에 적용한 (새 상태, 체결 목록). 입력은 바꾸지 않습니다.

    day_opens 는 종목마다 그날 첫 봉의 시가입니다. 돈·보유는 여기서 바꾸고, 체결 목록은 ledger.fill_event 로 장부에 적습니다.
    연속 거래가 끝난 뒤의 봉(국내 단일가)에서는 체결하지 않습니다.
    """
    new = state.copy()
    fills: list[Fill] = []
    for symbol, bar in bars.items():
        pos = new.positions.get(symbol)
        orders = [o for o in new.pending.values() if o.symbol == symbol]
        if (pos is None and not orders) or not day.open_ts <= bar.t < day.trade_end_ts:
            continue
        done = step_symbol(bar, pos, orders, day_opens.get(symbol), cost, day.market)
        for fill in done:
            _apply_fill(new, fill, day, bar)
        fills += done
        if pos is not None and not done and bar.v > 0:
            pos.bars_held += 1
            pos.high_since_entry = max(pos.high_since_entry, bar.h)
            pos.last_price = bar.c
    return new, fills


def _apply_fill(state: AccountState, fill: Fill, day: MarketDay, bar: Bar) -> None:
    amount = fill.qty * fill.price
    if fill.side == "BUY":
        state.cash = round(state.cash - amount - fill.fee, 6)
        state.positions[fill.symbol] = _new_position(fill, day.date, bar)
        state.entered_today.add((fill.symbol, fill.method_id))
    else:
        state.cash = round(state.cash + amount - fill.fee - fill.tax, 6)
        del state.positions[fill.symbol]
        state.last_exit[fill.symbol] = LastExit(fill.method_id, fill.price, fill.ts, day.date, 0, fill.reason_code)
        if fill.reason_code in STOP_CODES:
            state.stopped_today.add(fill.symbol)
    # 산 주문도, 판 뒤에 남은 주문도 이 종목에는 더 필요 없습니다
    state.pending = {k: o for k, o in state.pending.items() if o.symbol != fill.symbol}


def drop_day_orders(state: AccountState) -> AccountState:
    """연속 거래가 끝나 걸린 주문을 없앱니다. 체결되지 못한 시장가 매도만 남아 다음 거래일 첫 봉에 팔립니다."""
    return replace(state.copy(), pending={k: o for k, o in state.pending.items() if o.kind == "market"})
