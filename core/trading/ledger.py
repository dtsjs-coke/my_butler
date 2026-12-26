"""장부: 돈과 주식이 움직인 기록 (설계 7.2장). 현금과 보유는 언제든 장부에서 다시 계산합니다.

사건 종류와 꼭 있어야 하는 칸 (모두 ts 필요)
  open     cash                                      맨 처음 한 번
  deposit  amount                                    돈 넣기
  withdraw amount                                    돈 빼기
  buy      symbol qty price fee method day ref       (method_stop, reason_code, reason)
  sell     symbol qty price fee tax day ref          (reason_code, reason)
  adjust   symbol qty price day                      실거래에서 사용자가 봇 보유분을 직접 판 경우. 그 가격에 판 것으로 계산
  split    symbol price_ratio qty_ratio price day ref  액면분할·병합. 가격이 price_ratio 배, 수량이 qty_ratio 배가 됨.
                                                     1주가 안 되는 나머지는 price(조정 뒤 가격)에 판 것으로 계산
  reset    cash                                      여기부터 새로 계산(기록과 ref 는 남음)

- 같은 ref 는 한 번만 셉니다. 돈·수량이 음수가 되는 사건은 LedgerError 입니다.
- seq 는 1부터 1씩 늘어납니다. 건너뛰면 LedgerError 입니다.
- pnl, cash_after 는 record() 가 채웁니다. 다시 계산한 값과 다르면 LedgerError 입니다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Iterable, Mapping

from core.trading.fills import Fill
from core.trading.models import LastExit, Position
from core.trading.storage import append_jsonl, read_jsonl

_EPS = 1e-4         # 6자리 반올림이 쌓여 생기는 차이는 봐 줍니다


class LedgerError(Exception):
    """장부에 넣을 수 없는 사건이거나, 장부의 앞뒤가 맞지 않음."""


@dataclass
class LedgerState:
    cash: float = 0.0
    invested: float = 0.0                   # 시작 금액 + 넣은 돈 − 뺀 돈
    realized_pnl: float = 0.0               # 수수료·세금을 뺀 실현 손익
    positions: dict[str, Position] = field(default_factory=dict)
    last_exit: dict[str, LastExit] = field(default_factory=dict)
    refs: set[str] = field(default_factory=set)
    seq: int = 0
    opened: bool = False

    def copy(self) -> "LedgerState":
        return replace(self, positions={k: replace(p) for k, p in self.positions.items()},
                       last_exit=dict(self.last_exit), refs=set(self.refs))


# ---------------------------------------------------------------- 칸 읽기
def _number(event: dict, key: str, minimum: float = 0.0, above: bool = True, default: float | None = None) -> float:
    value = event.get(key, default)
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if not ok or value < minimum or (above and value == minimum):
        raise LedgerError(f"장부 {event.get('type')} 기록의 {key} 값이 올바르지 않습니다: {value!r}")
    return value


def _text(event: dict, key: str) -> str:
    value = event.get(key)
    if not isinstance(value, str) or not value:
        raise LedgerError(f"장부 {event.get('type')} 기록에 {key} 값이 없습니다.")
    return value


# ---------------------------------------------------------------- 사건 적용
def _spend(state: LedgerState, amount: float) -> None:
    cash = round(state.cash - amount, 6)
    if cash < -_EPS:
        raise LedgerError(f"돈이 모자랍니다. 남은 돈 {state.cash:,.2f}, 필요한 돈 {amount:,.2f}")
    state.cash = cash


def _buy(state: LedgerState, e: dict) -> None:
    symbol, qty, price, fee = _text(e, "symbol"), _number(e, "qty"), _number(e, "price"), _number(e, "fee", above=False)
    method, day, ts = _text(e, "method"), _text(e, "day"), int(e["ts"])
    stop = None if e.get("method_stop") is None else _number(e, "method_stop")
    _spend(state, qty * price + fee)
    pos = state.positions.get(symbol)
    if pos is None:
        state.positions[symbol] = Position(symbol, qty, price, ts, day, method, stop, high_since_entry=price,
                                           cost_buy=fee, last_price=price)
        return
    # 한 주문이 여러 번에 나눠 체결된 경우: 평균 가격으로 합칩니다
    total = pos.qty + qty
    pos.entry_price = (pos.entry_price * pos.qty + price * qty) / total
    pos.qty = total
    pos.cost_buy = round(pos.cost_buy + fee, 6)
    pos.high_since_entry = max(pos.high_since_entry, price)


def _reduce(state: LedgerState, e: dict) -> float:
    """sell 과 adjust. 이 사건의 손익을 돌려줍니다."""
    symbol, qty, price = _text(e, "symbol"), _number(e, "qty"), _number(e, "price")
    fee, tax = _number(e, "fee", above=False, default=0.0), _number(e, "tax", above=False, default=0.0)
    day = _text(e, "day")
    pos = state.positions.get(symbol)
    held = pos.qty if pos else 0
    if pos is None or qty > held + 1e-9:
        raise LedgerError(f"{symbol} 보유 수량({held:g})보다 많이({qty:g}) 팔 수 없습니다.")
    buy_fee = pos.cost_buy * min(qty / held, 1.0)
    pnl = round((price - pos.entry_price) * qty - buy_fee - fee - tax, 6)
    state.cash = round(state.cash + qty * price - fee - tax, 6)
    state.realized_pnl = round(state.realized_pnl + pnl, 6)
    pos.qty -= qty
    pos.cost_buy = round(pos.cost_buy - buy_fee, 6)
    if pos.qty <= 1e-9:
        del state.positions[symbol]
    state.last_exit[symbol] = LastExit(pos.method_id, price, int(e["ts"]), day, 0, str(e.get("reason_code") or ""))
    return pnl


def split_position(pos: Position, price_ratio: float, qty_ratio: float) -> tuple[Position | None, float, float]:
    """분할 뒤의 (보유, 1주가 안 되는 나머지 수량, 그 나머지 몫의 살 때 수수료). 1주도 안 남으면 보유는 None."""
    total = pos.qty * qty_ratio
    qty = math.floor(total + 1e-6)
    rest = max(total - qty, 0.0)
    fee = pos.cost_buy if qty < 1 else round(pos.cost_buy * rest / total, 6)

    def moved(price: float | None) -> float | None:
        return None if price is None else price * price_ratio

    after = replace(pos, qty=qty, entry_price=moved(pos.entry_price), method_stop=moved(pos.method_stop),
                    high_since_entry=moved(pos.high_since_entry), stop_price=moved(pos.stop_price),
                    last_price=moved(pos.last_price), cost_buy=round(pos.cost_buy - fee, 6))
    return (after if qty >= 1 else None), rest, fee


def _split(state: LedgerState, e: dict) -> float:
    """나머지를 돈으로 받은 손익을 돌려줍니다. 가지고 있지 않아도 판 기록이 있으면 판 가격을 고칩니다."""
    symbol, day = _text(e, "symbol"), _text(e, "day")
    price_ratio, qty_ratio, price = _number(e, "price_ratio"), _number(e, "qty_ratio"), _number(e, "price")
    pos, last = state.positions.get(symbol), state.last_exit.get(symbol)
    if pos is None and last is None:
        raise LedgerError(f"{symbol} 은 가지고 있지도, 판 적도 없어 분할을 적을 수 없습니다.")
    if last is not None:
        state.last_exit[symbol] = replace(last, price=last.price * price_ratio)
    if pos is None:
        return 0.0
    after, rest, fee = split_position(pos, price_ratio, qty_ratio)
    pnl = round((price - pos.entry_price * price_ratio) * rest - fee, 6)
    state.cash = round(state.cash + rest * price, 6)
    state.realized_pnl = round(state.realized_pnl + pnl, 6)
    if after is not None:
        state.positions[symbol] = after
    else:
        del state.positions[symbol]
        state.last_exit[symbol] = LastExit(pos.method_id, price, int(e["ts"]), day, 0, "")
    return pnl


def _apply_into(state: LedgerState, event: dict) -> dict | None:
    """state 를 직접 바꾸고, 계산한 칸을 채운 사건을 돌려줍니다. 이미 있는 ref 면 None."""
    if not isinstance(event, dict):
        raise LedgerError("장부 기록의 모양이 올바르지 않습니다.")
    kind = event.get("type")
    _number(event, "ts", above=False)
    seq = event.get("seq", state.seq + 1)
    if isinstance(seq, bool) or seq != state.seq + 1:
        raise LedgerError(f"장부의 번호가 이어지지 않습니다. {state.seq + 1}번이어야 하는데 {seq}번입니다.")
    if (kind == "open") == state.opened:
        raise LedgerError("시작 기록(open)은 장부 맨 앞에 한 번만 있어야 합니다.")

    ref = _text(event, "ref") if kind in ("buy", "sell", "split") or event.get("ref") is not None else None
    if ref is not None and ref in state.refs:
        state.seq = seq
        return None

    pnl = None
    if kind in ("open", "reset"):
        cash = _number(event, "cash", above=False)
        state.cash, state.invested, state.realized_pnl, state.opened = cash, cash, 0.0, True
        state.positions, state.last_exit = {}, {}
    elif kind == "deposit":
        amount = _number(event, "amount")
        state.cash, state.invested = round(state.cash + amount, 6), round(state.invested + amount, 6)
    elif kind == "withdraw":
        amount = _number(event, "amount")
        _spend(state, amount)
        state.invested = round(state.invested - amount, 6)
    elif kind == "buy":
        _buy(state, event)
    elif kind in ("sell", "adjust"):
        pnl = _reduce(state, event)
    elif kind == "split":
        pnl = _split(state, event)
    else:
        raise LedgerError(f"모르는 장부 기록입니다: {kind!r}")

    state.seq = seq
    if ref is not None:
        state.refs.add(ref)
    computed = {"cash_after": state.cash} if pnl is None else {"pnl": pnl, "cash_after": state.cash}
    for key, value in computed.items():
        if key in event and abs(_number(event, key, -math.inf) - value) > 0.01:
            raise LedgerError(f"장부 {seq}번의 {key} 값({event[key]})이 다시 계산한 값({value})과 다릅니다.")
    return {"seq": seq, **event, **computed}


def apply(state: LedgerState, event: dict) -> LedgerState:
    """사건 하나를 적용한 새 상태. 입력은 바꾸지 않습니다. 틀린 사건이면 LedgerError."""
    new = state.copy()
    _apply_into(new, event)
    return new


def replay(events: Iterable[dict]) -> LedgerState:
    """처음부터 다시 계산합니다."""
    state = LedgerState()
    for event in events:
        _apply_into(state, event)
    return state


# ---------------------------------------------------------------- 파일
def record(path: str, state: LedgerState, event: dict, sync: bool = False) -> tuple[LedgerState, dict | None]:
    """사건을 확인하고 파일에 적은 뒤 (새 상태, 적은 줄)을 돌려줍니다. 이미 있는 ref 면 (그대로, None).

    먼저 계산해 보고 틀린 사건이면 파일에 적지 않습니다. 저장에 실패하면 예외이고 상태도 바뀌지 않습니다.
    """
    new = state.copy()
    line = _apply_into(new, event)
    if line is None:
        return state, None
    append_jsonl(path, line, sync=sync)
    return new, line


def load(path: str) -> tuple[LedgerState, list[dict], bool]:
    """(상태, 사건 목록, 깨진 마지막 줄을 버렸는지). 중간이 깨졌으면 CorruptFileError, 앞뒤가 안 맞으면 LedgerError."""
    events, dropped = read_jsonl(path)
    return replay(events), events, dropped


def fill_event(fill: Fill, day: str) -> dict:
    """체결을 장부 사건으로 바꿉니다. record 가 seq, pnl, cash_after 를 채웁니다."""
    event = {"ts": fill.ts, "type": fill.side.lower(), "symbol": fill.symbol, "qty": fill.qty, "price": fill.price,
             "fee": fill.fee, "tax": fill.tax, "method": fill.method_id, "day": day,
             "reason_code": fill.reason_code, "reason": fill.reason, "ref": fill.ref}
    if fill.side == "BUY":
        event["method_stop"] = fill.method_stop
    return event


# ---------------------------------------------------------------- 성적
def _tally() -> dict:
    return {"closes": 0, "wins": 0, "win_rate_pct": None, "pnl": 0.0, "open_pnl": 0.0, "cost": 0.0}


def stats(events: Iterable[dict], last: Mapping[str, float] | None = None) -> dict:
    """{"total", "by_method", "by_symbol"} 마다 {청산 수, 이익 청산 수, 승률, 손익, 안 판 것의 손익, 비용}. 마지막 reset 뒤만 셉니다.

    pnl 은 판 것만의 손익입니다. last(종목별 지금 가격)를 주면 아직 가지고 있는 것의 손익을 open_pnl 에 담습니다.
    화면은 둘을 더해 보여 줍니다. 판 것만 보면 물려 있는 종목이 빠져 실제보다 좋아 보입니다.
    청산 = 가진 수량을 다 판 때. 여러 번에 나눠 팔렸어도 한 번으로 셉니다. 승률 = 이익 청산 / 전체 청산 (ADR-0018).
    adjust(사용자가 직접 판 것)와 split 의 나머지는 손익에는 넣고 청산 수에는 넣지 않습니다.
    """
    total, by_method, by_symbol = _tally(), {}, {}
    state = LedgerState()
    open_pnl: dict[str, float] = {}         # 아직 다 팔지 않은 종목의 지금까지 손익
    for event in events:
        symbol = event.get("symbol")
        before = state.positions.get(symbol)
        method = before.method_id if before else event.get("method")
        line = _apply_into(state, event)
        if line is None:
            continue
        kind = line["type"]
        if kind == "reset":
            total, by_method, by_symbol, open_pnl = _tally(), {}, {}, {}
        if kind not in ("buy", "sell", "adjust", "split") or (kind == "split" and before is None):
            continue
        rows = (total, by_method.setdefault(method, _tally()), by_symbol.setdefault(symbol, _tally()))
        pnl = line.get("pnl", 0.0)
        open_pnl[symbol] = open_pnl.get(symbol, 0.0) + pnl
        closed = kind != "buy" and symbol not in state.positions
        for row in rows:
            row["pnl"] = round(row["pnl"] + pnl, 6)
            row["cost"] = round(row["cost"] + line.get("fee", 0.0) + line.get("tax", 0.0), 6)
            if closed and kind == "sell":
                row["closes"] += 1
                row["wins"] += open_pnl[symbol] > 0
                row["win_rate_pct"] = round(row["wins"] / row["closes"] * 100.0, 1)
        if closed:
            del open_pnl[symbol]
    for symbol, pos in state.positions.items():
        if last and symbol in last:
            gain = (last[symbol] - pos.entry_price) * pos.qty - pos.cost_buy
            for row in (total, by_method[pos.method_id], by_symbol[symbol]):
                row["open_pnl"] = round(row["open_pnl"] + gain, 6)
    return {"total": total, "by_method": by_method, "by_symbol": by_symbol}
