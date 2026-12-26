"""매매 판단 (설계 6장). 백테스트·가상·실거래가 모두 이 파일로 판단합니다.

한 판단 주기에 부르는 순서 (모두 순수 함수. 입력을 바꾸지 않고 새 값을 돌려줍니다)
  state = begin_day(state, view)              거래일이 바뀌었을 때만 하루 기준을 새로 잡습니다
  decision = decide(cfg, view, state, flags)  마감된 봉만 보고 다음 봉부터 낼 주문을 정합니다
  state = accept(state, decision)             정한 주문을 '걸린 주문'으로 바꿉니다(가상·시험)
  state, fills = fills.step_account(...)      다음 봉에서 체결을 계산합니다(가상·시험)

판단 순서(바꾸지 않습니다): 장 시간 → 하루 손실 → 보유 종목 → 새로 살 후보 → 걸린 매수 주문 → 자리 → 수량 → 재주문 → 주문 상한.
시장가로 파는 주문(손절·정리)과 취소는 재주문 문턱과 주문 상한에 막히지 않습니다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Iterable

from core.trading.fills import buy_cost, drop_day_orders
from core.trading.filters import FILTERS
from core.trading.guards import entry_stop_pct, flatten_window_sec, stop_line, take_profit_price, time_exit
from core.trading.methods.base import DATA_SHORT_ID, Method, default_params, first_failure
from core.trading.methods.registry import METHODS
from core.trading.models import (BAR_SECONDS, DATA_CODES, DAY_SECONDS, AccountConfig, AccountState, Check, Decision,
                                 EntrySignal, ExitResult, Intent, MarketView, PendingOrder, Position, RunFlags,
                                 SymbolDecision, SymbolView, money, round_price)

# ---------------------------------------------------------------- 사용자에게 보여 줄 문장
_TEXT = {
    "MARKET_CLOSED": "지금은 거래 시간이 아닙니다.",
    "DATA_SHORT": "시세 자료가 아직 모자라 판단하지 않습니다.",
    "DATA_STALE": "새 시세가 들어오지 않아 판단하지 않습니다.",
    "DATA_UNTRUSTED": "시세를 믿을 수 없어 판단하지 않습니다.",
    "USER_HOLDING": "이미 직접 가지고 있는 종목이라 봇이 사지 않습니다.",
    "WARNING_STOCK": "거래정지·정리매매 같은 매수 유의 종목이라 사지 않습니다.",
    "LOCKED": "확인되지 않은 주문이 있어 이 종목은 사고팔지 않습니다. 화면에서 주문을 확인해 주세요.",
    "CONFIG_INVALID": "설정에 틀린 값이 있어 새로 사지 않습니다. 가진 종목은 계속 지킵니다.",
    "BUY_PAUSED": "새로 사기를 멈춰 둔 상태입니다. 가진 종목은 계속 지킵니다.",
    "DAY_HALTED": "하루 손실 한도에 닿아 오늘은 새로 사지 않습니다.",
    "REBUY_BLOCKED": "오늘 손절선에 닿아 판 종목이라 오늘은 다시 사지 않습니다.",
    "USER_SELL": "팔기를 눌러 지금 가격에 팝니다.",
    "ONCE_PER_DAY": "'{method}' 기법은 하루에 한 번만 삽니다. 오늘은 이미 샀습니다.",
    "ORDER_LIMIT": "주문 횟수 상한(1시간 {hour}번, 하루 {day}번)에 닿아 새 주문을 내지 않습니다.",
    "BELOW_ONE_SHARE": "한 종목에 쓸 수 있는 돈으로 1주를 살 수 없습니다(1주 {price}).",
    "NO_CASH": "남은 현금이 모자라 1주를 살 수 없습니다(1주 {price}).",
    "DAILY_LOSS": "오늘 손실이 한도({limit:g}%)에 닿았습니다. 오늘 시작 {base}, 지금 {equity}. 걸린 주문을 취소하고 가진 종목을 모두 팝니다.",
    "FLATTEN": "하루를 넘기지 않으려고 장이 끝나기 전에 지금 가격에 팝니다.",
    "MAX_HOLD": "산 지 거래일로 {days}일이 지나 지금 가격에 팝니다.",
    "STOP_LOSS": "현재가({price})가 손절가({stop}) 이하라 지금 가격에 팝니다.",
    "METHOD_STOP": "현재가({price})가 산 기법의 손절선({stop}) 이하라 지금 가격에 팝니다.",
    "TRAILING_STOP": "현재가({price})가 최고가를 따라 올린 손절가({stop}) 이하라 지금 가격에 팝니다.",
    "TAKE_PROFIT": "산 가격보다 {pct:g}% 오른 가격에 익절합니다.",
}


def explain(code: str, **facts) -> str:
    """사유 코드 → 사용자가 그대로 읽는 문장. 기법과 거르개의 자세한 이유는 각자의 reason·note 를 씁니다."""
    return _TEXT[code].format(**facts)


def _join(*sentences: str) -> str:
    return " ".join(s for s in sentences if s)


# ---------------------------------------------------------------- 준비할 시세
READY_BARS, READY_DAYS = 400, 300       # 이어서 계산하는 평균의 시작점 영향이 거의 사라지도록 넉넉히 받습니다


def needed_bars(cfg: AccountConfig, held_methods: Iterable[str] = ()) -> tuple[int, int]:
    """(판단 봉 수, 일봉 수). 시세를 준비하는 쪽(가상·실거래·기법 시험)이 모두 이 값을 씁니다.

    켠 기법과 켠 거르개를 계산할 수 있는 개수입니다. held_methods 는 가진 종목을 산 기법입니다(꺼 두었어도 팔 때 씁니다).
    """
    held = set(held_methods)
    count = {"intraday": READY_BARS, "daily": READY_DAYS}
    for key, switch in cfg.methods.items():
        method = METHODS.get(key)
        if method is None or not (switch.on or key in held):
            continue
        spec = method.spec
        needs = [spec.needs_bars(switch.params)]
        needs += [FILTERS[name].spec.needs_bars(rule.params) for name, rule in cfg.filters.items()
                  if rule.on and name in FILTERS and name not in spec.skip_filters]
        count[spec.timeframe] = max(count[spec.timeframe], *needs)
    return count["intraday"], count["daily"]


# ---------------------------------------------------------------- 평가액과 하루 시작
def _price_now(view: MarketView, symbol: str) -> float | None:
    """지금 가격. 없거나 믿을 수 없으면 None."""
    seen = view.symbols.get(symbol)
    price = seen.last_price if seen is not None else None
    return price if price is not None and 0 < price < math.inf else None


def account_equity(state: AccountState, view: MarketView) -> float:
    """현금 + 가진 주식. 시세가 끊긴 종목은 마지막으로 본 가격을 씁니다."""
    return state.cash + sum(pos.qty * (_price_now(view, symbol) or pos.last_price)
                            for symbol, pos in state.positions.items())


def begin_day(state: AccountState, view: MarketView) -> AccountState:
    """거래일이 새로 시작됐을 때만 하루 기준을 새로 잡습니다. 같은 날에는 몇 번을 불러도(재시작해도) 그대로입니다."""
    if view.day.date <= state.day:
        return state

    def days_since(symbol: str, day: str, before: int) -> int:
        if day >= view.day.date:
            return 0                            # 오늘 산(판) 종목. 장부에서 상태를 다시 만든 날에 생깁니다
        seen = view.symbols.get(symbol)
        counted = seen.daily.days_since(day) if seen is not None and seen.daily is not None else 0
        return max(before + 1, counted)         # 꺼져 있던 동안 지난 거래일은 일봉으로 셉니다

    new = drop_day_orders(state)
    new.day_start_equity = round(account_equity(state, view), 6)
    new.day = view.day.date
    new.day_halted = False
    new.stopped_today, new.entered_today = set(), set()
    new.order_times = [t for t in state.order_times if t > view.now - DAY_SECONDS]
    for symbol, pos in new.positions.items():
        pos.days_held = days_since(symbol, pos.entry_day, pos.days_held)
    new.last_exit = {symbol: replace(last, days_ago=days_since(symbol, last.day, last.days_ago))
                     for symbol, last in state.last_exit.items()}
    return new


# ---------------------------------------------------------------- 수량
def size_order(cfg: AccountConfig, equity: float, free_cash: float, limit_price: float,
               invested: float = 0.0) -> tuple[int, str]:
    """(살 수량, 사유 코드). 1주도 못 사면 (0, "NO_CASH" | "BELOW_ONE_SHARE").

    free_cash : 걸린 매수 주문에 잡아 둔 돈을 뺀 현금
    invested  : 가진 종목을 산 돈 + 걸린 매수 주문에 잡아 둔 돈 (실거래의 총액 한도 계산에 씀)
    """
    usable = free_cash - equity * cfg.limits.cash_reserve_pct / 100.0
    budgets = [equity * cfg.limits.position_pct / 100.0]
    if cfg.real_limits is not None:
        budgets += [cfg.real_limits.max_order_amount, cfg.real_limits.budget_total - invested]
    one_share = buy_cost(1, limit_price, cfg.cost)
    qty = math.floor(min(usable, *budgets) / one_share)
    if qty >= 1:
        return qty, "ENTRY"
    return 0, "NO_CASH" if usable < one_share else "BELOW_ONE_SHARE"


# ---------------------------------------------------------------- 판단
@dataclass(frozen=True)
class _Plan:
    """한 종목을 어떤 기법으로 어떤 가격에 사고 싶은지."""
    symbol: str
    method_id: str
    kind: str
    price: float | None
    trigger_base: str
    trigger: float
    cap_pct: float
    size_price: float           # 수량을 정할 때 쓰는 가격(가장 비싸게 살 때)
    strength: float
    method_stop: float | None
    reason: str
    rank: tuple[int, int]       # (우선순위, 목록 순서)


@dataclass(frozen=True)
class _Look:
    """기법 하나를 살펴본 결과. plan 이 없으면 code·reason 이 사지 않는 이유."""
    plan: _Plan | None
    code: str
    reason: str


def decide(cfg: AccountConfig, view: MarketView, state: AccountState, flags: RunFlags = RunFlags()) -> Decision:
    """다음 봉이 시작되기 직전에 부릅니다. 같은 입력이면 항상 같은 결과이고 입력을 바꾸지 않습니다."""
    return _Cycle(cfg, view, state, flags).run()


class _Cycle:
    """판단 한 번 동안만 쓰는 작업대. 바꾸는 것은 이 객체 안의 목록뿐입니다."""

    def __init__(self, cfg: AccountConfig, view: MarketView, state: AccountState, flags: RunFlags):
        self.cfg, self.view, self.state, self.flags = cfg, view, state, flags
        self.now, self.day, self.market = view.now, view.day, cfg.market
        self.equity = account_equity(state, view)
        self.intents: list[Intent] = []
        self.results: dict[str, SymbolDecision] = {}
        self.locked: list[PendingOrder] = []        # 잠긴 종목의 매수 주문. 건드리지 않지만 돈과 자리는 차지합니다
        self.buys = {o.symbol: o for o in state.pending.values() if o.side == "BUY"}
        self.sells = {o.symbol: o for o in state.pending.values() if o.side == "SELL"}
        self.listed = [item.symbol for item in cfg.symbols]
        # 목록에서 뺐어도 가지고 있거나 주문이 걸린 종목은 끝까지 다룹니다
        self.symbols = list(dict.fromkeys([*self.listed, *state.positions, *self.buys]))
        self.orders_hour = sum(1 for t in state.order_times if t > self.now - 3600)
        self.orders_day = sum(1 for t in state.order_times if t >= self.day.open_ts)

    def run(self) -> Decision:
        if self.day.market != self.market:
            raise ValueError("계좌와 시세의 시장이 다릅니다")
        if not self.day.open_ts <= self.now < self.day.trade_end_ts:
            return self._closed()
        if self.state.day != self.day.date:
            raise ValueError("decide 앞에 begin_day 를 불러 하루 기준을 잡아야 합니다")

        base = self.state.day_start_equity
        loss = base > 0 and self.equity <= base * (1.0 - self.cfg.limits.daily_loss_pct / 100.0)
        loss_text = explain("DAILY_LOSS", limit=self.cfg.limits.daily_loss_pct, base=money(self.market, base),
                            equity=money(self.market, self.equity)) if loss else ""

        for symbol, pos in self._held():
            self._holding(symbol, pos, loss_text)
        kept, fresh = self._candidates(loss_text)
        self._assign(kept, fresh)

        halt = None if not loss else ("stop" if self.cfg.kind == "real" else "day")
        code, reason = ("DAILY_LOSS", loss_text) if loss else self._account_summary()
        return Decision(self.now, tuple(self.intents), tuple(self.results[s] for s in self.symbols), code, reason, halt)

    # ---- 1. 장이 닫혀 있을 때
    def _closed(self) -> Decision:
        text = explain("MARKET_CLOSED")
        rows = []
        for symbol in self.symbols:
            pos = self.state.positions.get(symbol)
            rows.append(SymbolDecision(symbol, "holding" if pos else "waiting", "MARKET_CLOSED", text, {},
                                       pos.method_id if pos else None, pos.stop_price if pos else None,
                                       pos.stop_code if pos else None))
        return Decision(self.now, (), tuple(rows), "MARKET_CLOSED", text, None)

    # ---- 주문 의도 만들기
    def _over_limit(self) -> bool:
        return (self.orders_hour >= self.cfg.limits.orders_per_hour
                or self.orders_day >= self.cfg.limits.orders_per_day)

    def _limit_text(self) -> str:
        return explain("ORDER_LIMIT", hour=self.cfg.limits.orders_per_hour, day=self.cfg.limits.orders_per_day)

    def _emit(self, intent: Intent) -> None:
        self.intents.append(intent)
        if intent.op in ("place", "replace"):
            self.orders_hour += 1
            self.orders_day += 1

    def _touch(self, op: str, order: PendingOrder, code: str, reason: str) -> None:
        """걸린 주문을 취소하거나("cancel") 그대로 둡니다("keep")."""
        self._emit(Intent(op, order.symbol, order.side, order.kind, order.qty, order.price, order.trigger_base,
                          order.trigger, order.method_id, code, reason, order.local_id))

    def _sell(self, pos: Position, old: PendingOrder | None, kind: str, price: float | None, code: str,
              reason: str) -> None:
        self._emit(Intent("replace" if old else "place", pos.symbol, "SELL", kind, pos.qty, price, "price", 0.0,
                          pos.method_id, code, reason, old.local_id if old else None))

    def _keep_note(self, order: PendingOrder, new: float, old: float, scale: float) -> str | None:
        """8. 재주문: 걸린 주문을 그대로 둘 까닭. 바꿔 내야 하면 None.

        그대로 둘 때는 주문을 낼 때의 문장(order.reason)에 이 까닭을 붙입니다. 지금 값으로 새 문장을 만들면 걸린 가격과 맞지 않습니다.
        """
        if new == old:
            return ""
        if abs(new - old) / scale * 100.0 < self.cfg.limits.reprice_pct:
            return "가격 차이가 작아 이 주문을 그대로 둡니다."
        if self.now - order.placed_ts < self.cfg.limits.reprice_min_sec:
            return "주문한 지 얼마 안 되어 이 주문을 그대로 둡니다."
        return None

    # ---- 3. 보유 종목
    def _held(self) -> list[tuple[str, Position]]:
        return [(s, self.state.positions[s]) for s in self.symbols if s in self.state.positions]

    def _params(self, method: Method):
        """기법 값. 꺼 둔 기법도 산 종목의 매도에는 계속 씁니다."""
        switch = self.cfg.methods.get(method.spec.id)
        return switch.params if switch is not None else default_params(method.spec.params, self.market)

    def _holding(self, symbol: str, pos: Position, loss_text: str) -> None:
        line = stop_line(self.cfg, pos)
        stop, stop_code = line or (None, None)

        def done(code: str, reason: str, status: str = "holding", checks: dict | None = None,
                 target: float | None = None) -> None:
            self.results[symbol] = SymbolDecision(symbol, status, code, reason, checks or {}, pos.method_id, stop,
                                                  stop_code, target)

        seen = self.view.symbols.get(symbol)
        if seen is not None and seen.blocked_code == "LOCKED":
            if symbol in self.buys:
                self.locked.append(self.buys[symbol])
            return done("LOCKED", explain("LOCKED"), "blocked")
        if symbol in self.buys:                 # 나눠 체결되는 중에 남은 매수 주문은 더 기다리지 않습니다
            self._touch("cancel", self.buys[symbol], "HOLD", "이미 산 종목이라 남은 매수 주문을 취소합니다.")

        order = self.sells.get(symbol)
        if order is not None and order.kind == "market":
            self._touch("keep", order, order.reason_code, order.reason)
            return done(order.reason_code, _join(order.reason, "파는 중입니다."))

        code, reason = self._must_sell(symbol, pos, stop, stop_code, loss_text)
        checks, target = {}, ExitResult((), "hold", None, "")
        if code is None:
            data_code = self._data_problem(pos.method_id, seen)
            if data_code is not None:
                if order is not None:
                    self._touch("keep", order, order.reason_code, order.reason)
                text = _join(explain(data_code), f"손절가는 {money(self.market, stop)} 그대로입니다." if stop else "")
                return done(data_code, text, target=order.price if order else None)
            method = METHODS.get(pos.method_id)
            if method is not None:
                x = seen.daily if method.spec.timeframe == "daily" else seen.ctx
                target = method.exit(x, self._params(method), pos, self.cfg.cost)
                checks[f"method:{pos.method_id}"] = target.checks
            if target.action == "market":
                code, reason = "METHOD_EXIT", target.reason
        if code is not None:
            self._sell(pos, order, "market", None, code, reason)
            return done(code, reason, checks=checks)
        self._limit_sell(pos, order, target, stop, checks, done)

    def _must_sell(self, symbol: str, pos: Position, stop: float | None, stop_code: str | None,
                   loss_text: str) -> tuple[str | None, str]:
        """기법을 보기 전에 지금 팔아야 하는 이유. 없으면 (None, "")."""
        if loss_text:
            return "DAILY_LOSS", loss_text
        if symbol in self.flags.sell_now:
            return "USER_SELL", explain("USER_SELL")
        code = time_exit(self.cfg, pos, self.day, self.now)
        if code is not None:
            return code, explain(code, days=pos.days_held)
        price = _price_now(self.view, symbol)
        if stop is not None and price is not None and price <= stop:
            return stop_code, explain(stop_code, price=money(self.market, price), stop=money(self.market, stop))
        return None, ""

    def _data_problem(self, method_id: str, seen: SymbolView | None) -> str | None:
        """이 기법이 볼 시세가 없거나 믿을 수 없으면 사유 코드."""
        if seen is None:
            return "DATA_SHORT"
        if seen.blocked_code in DATA_CODES:
            return seen.blocked_code
        method = METHODS.get(method_id)
        daily = method is not None and method.spec.timeframe == "daily"
        return "DATA_SHORT" if (seen.daily if daily else seen.ctx) is None else None

    def _limit_sell(self, pos: Position, order: PendingOrder | None, target: ExitResult, stop: float | None,
                    checks: dict, done) -> None:
        """기법의 목표와 익절 중 낮은 가격에 매도 주문 하나를 걸어 둡니다."""
        wants = []
        if target.action == "limit" and target.price is not None and math.isfinite(target.price):
            wants.append((target.price, "METHOD_EXIT", target.reason))
        profit = take_profit_price(self.cfg, pos)
        if profit is not None:
            wants.append((profit, "TAKE_PROFIT", explain("TAKE_PROFIT", pct=self.cfg.guard("take_profit")["pct"])))
        stop_text = f"손절가는 {money(self.market, stop)}입니다." if stop is not None else "손절은 꺼져 있습니다."

        if not wants:
            if order is not None:
                self._touch("cancel", order, "HOLD", _join("매도 주문을 취소합니다.", target.reason))
            return done("HOLD", _join("보유 중입니다.", target.reason, stop_text), checks=checks)

        price, code, reason = min(wants, key=lambda want: want[0])
        price = round_price(self.market, price, "SELL")
        note = self._keep_note(order, price, order.price, order.price) if order is not None else None
        if note is not None:
            self._touch("keep", order, order.reason_code, order.reason)
            price, reason = order.price, _join(order.reason, note)
        elif self._over_limit():
            if order is not None:
                self._touch("keep", order, "ORDER_LIMIT", self._limit_text())
            return done("ORDER_LIMIT", _join("보유 중입니다.", self._limit_text(), stop_text), checks=checks,
                        target=order.price if order else None)
        else:
            reason = _join(reason, f"지정가 {money(self.market, price)}.")
            self._sell(pos, order, "limit", price, code, reason)
        done("HOLD", _join("보유 중입니다.", reason, stop_text), checks=checks, target=price)

    # ---- 4. 새로 살 후보
    def _buy_block(self, symbol: str, loss_text: str) -> tuple[str, str] | None:
        """기법과 상관없이 이 종목을 살 수 없는 이유."""
        seen = self.view.symbols.get(symbol)
        code = seen.blocked_code if seen is not None else "DATA_SHORT"
        if code is not None:
            return code, explain(code)
        if symbol not in self.listed:
            return "NO_SIGNAL", "종목 목록에서 뺀 종목이라 사지 않습니다."
        if loss_text:
            return "DAILY_LOSS", loss_text
        if self.flags.config_error:
            return "CONFIG_INVALID", explain("CONFIG_INVALID")
        if self.flags.buy_paused:
            return "BUY_PAUSED", explain("BUY_PAUSED")
        if self.state.day_halted:
            return "DAY_HALTED", explain("DAY_HALTED")
        if self.cfg.guard("no_rebuy_after_stop") is not None and symbol in self.state.stopped_today:
            return "REBUY_BLOCKED", explain("REBUY_BLOCKED")
        last = self.state.last_exit.get(symbol)
        if symbol in self.flags.sell_now or (
                last is not None and last.reason_code == "USER_SELL" and last.day == self.day.date):
            return "REBUY_BLOCKED", "오늘 직접 판 종목이라 오늘은 다시 사지 않습니다."
        return None

    def _candidates(self, loss_text: str) -> tuple[list[tuple[_Plan, PendingOrder]], list[_Plan]]:
        """(이미 주문이 걸린 후보, 새 후보). 살 수 없는 종목은 여기서 이유를 적고 걸린 주문을 취소합니다."""
        kept, fresh = [], []
        methods = sorted(((switch.priority or 0, key) for key, switch in self.cfg.methods.items()
                          if switch.on and key in METHODS), key=lambda item: item[0])
        for index, symbol in enumerate(self.symbols):
            if symbol in self.state.positions:
                continue
            order = self.buys.get(symbol)
            block = self._buy_block(symbol, loss_text)
            checks: dict = {}
            # 주문이 걸려 있으면 그 주문을 낸 기법만 봅니다. 더 센 기법이 나타나도 자리를 빼앗지 않습니다
            looks = []
            for priority, key in methods:
                if order is None or order.method_id == key:
                    looks.append(self._look(METHODS[key], symbol, (priority, index), checks))
                    if looks[-1].plan is not None:
                        break

            if block is not None:
                code, reason = block
                if order is not None and code == "LOCKED":
                    self.locked.append(order)
                elif order is not None:
                    self._touch("cancel", order, code, _join("매수 주문을 취소합니다.", reason))
                self.results[symbol] = SymbolDecision(symbol, "blocked", code, reason, checks)
            elif looks and looks[-1].plan is not None:
                plan = looks[-1].plan
                self.results[symbol] = SymbolDecision(symbol, "waiting", "ENTRY", plan.reason, checks, plan.method_id)
                if order is not None:
                    kept.append((plan, order))
                else:
                    fresh.append(plan)
            else:
                # 살 조건은 됐는데 거르개에 걸린 기법이 있으면 그 이유가 가장 궁금한 이유입니다
                nothing = "켜 둔 기법이 없습니다." if order is None else "이 주문을 낸 기법을 껐습니다."
                look = next((k for k in looks if k.code not in ("NO_SIGNAL", "DATA_SHORT")),
                            looks[0] if looks else _Look(None, "NO_SIGNAL", nothing))
                if order is not None:
                    self._touch("cancel", order, look.code, _join("매수 주문을 취소합니다.", look.reason))
                self.results[symbol] = SymbolDecision(symbol, "waiting", look.code, f"사지 않음: {look.reason}", checks)
        return kept, fresh

    def _look(self, method: Method, symbol: str, rank: tuple[int, int], checks: dict) -> _Look:
        """기법 하나와 거르개를 살펴봅니다. 검사 목록은 checks 에 넣습니다."""
        spec = method.spec
        seen = self.view.symbols.get(symbol)
        x = None if seen is None else (seen.daily if spec.timeframe == "daily" else seen.ctx)
        if x is None:
            return _Look(None, "DATA_SHORT", explain("DATA_SHORT"))
        result = method.entry(x, self._params(method), self.day, self.now, self.state.last_exit.get(symbol))
        checks[f"method:{spec.id}"] = result.checks

        failed: Check | None = None
        for filter_id, item in FILTERS.items():
            switch = self.cfg.filters.get(filter_id)
            if switch is None or not switch.on or filter_id in spec.skip_filters:
                continue
            rows = item.check(x, seen.daily, self.view.index_daily, spec, switch.params, self.day, self.now)
            checks[f"filter:{spec.id}:{filter_id}"] = rows
            failed = failed or first_failure(rows)

        if result.signal is None:
            short = any(check.id == DATA_SHORT_ID for check in result.checks)
            return _Look(None, "DATA_SHORT" if short else "NO_SIGNAL", result.reason)
        if spec.once_per_day and (symbol, spec.id) in self.state.entered_today:
            return _Look(None, "ONCE_PER_DAY", explain("ONCE_PER_DAY", method=spec.name))
        if failed is not None:
            return _Look(None, "DATA_SHORT" if failed.id == DATA_SHORT_ID else "FILTERED", failed.note)
        window = flatten_window_sec(self.cfg, spec.id)
        if window is not None and self.day.trade_end_ts - self.now <= window:
            return _Look(None, "FILTERED", "곧 장 마감 전 정리를 할 시간이라 새로 사지 않습니다.")
        return self._plan(spec.id, symbol, result.signal, result.reason, rank, _price_now(self.view, symbol))

    def _plan(self, method_id: str, symbol: str, signal: EntrySignal, reason: str, rank: tuple[int, int],
              last_price: float | None) -> _Look:
        """기법이 정한 가격을 주문할 수 있는 가격 단위로 맞춥니다."""
        no_price = _Look(None, "DATA_SHORT", "살 가격을 정할 수 없습니다.")
        if not all(math.isfinite(value) for value in (signal.price or 0.0, signal.trigger, signal.cap_pct)):
            return no_price
        price, trigger, size_price = signal.price, signal.trigger, signal.price
        if signal.kind == "breakout":
            trigger = round_price(self.market, trigger, "SELL")
            if signal.trigger_base == "price" and price is None:
                price = trigger * (1.0 + signal.cap_pct / 100.0)
            elif price is None:         # 그날 시가를 아직 모르므로 지금 가격으로 어림합니다. 체결 때 수량을 다시 맞춥니다
                size_price = ((last_price or 0.0) + trigger) * (1.0 + signal.cap_pct / 100.0)
        if price is not None:
            price = size_price = round_price(self.market, price, "BUY")
        if size_price is None or not 0 < size_price < math.inf:
            return no_price

        if signal.kind == "limit":
            text = _join(reason, f"지정가 {money(self.market, price)}.")
        else:
            line = money(self.market, trigger)
            if signal.trigger_base == "session_open":
                line = f"오늘 시작 가격보다 {line} 높은 가격"
            text = _join(reason, f"사는 기준은 {line}입니다.")
        strength = signal.strength if math.isfinite(signal.strength) else 0.0
        return _Look(_Plan(symbol, method_id, signal.kind, price, signal.trigger_base, trigger, signal.cap_pct,
                           size_price, strength, signal.method_stop, text, rank), "ENTRY", text)

    # ---- 5~9. 자리, 수량, 재주문, 주문 상한
    def _assign(self, kept: list[tuple[_Plan, PendingOrder]], fresh: list[_Plan]) -> None:
        held = self.state.positions
        reserved = sum(order.budget for order in [*self.locked, *(order for _, order in kept)])
        bought = sum(pos.qty * pos.entry_price for pos in held.values())

        def size(plan: _Plan, own: float = 0.0) -> tuple[int, str]:
            others = reserved - own             # 이 종목 말고 다른 매수 주문에 잡아 둔 돈
            return size_order(self.cfg, self.equity, self.state.cash - others, plan.size_price, bought + others)

        for plan, order in kept:
            code, reason = "ENTRY", plan.reason
            note = self._same_price(plan, order)
            if note is not None:
                self._touch("keep", order, order.reason_code, order.reason)
                reason = _join(order.reason, note)
            elif self._over_limit():
                code, reason = "ORDER_LIMIT", self._limit_text()
                self._touch("keep", order, code, reason)
            else:
                qty, _ = size(plan, order.budget)
                if qty < 1:                     # 가격이 올라 1주도 못 사게 되면 걸린 주문을 그대로 둡니다
                    self._touch("keep", order, order.reason_code, order.reason)
                    reason = _join(order.reason, "지금 가격으로는 1주도 살 수 없어 이 주문을 그대로 둡니다.")
                else:
                    reserved += self._buy(plan, qty, order) - order.budget
            self._result(plan, "buying", code, reason)

        taken = {*held, *(order.symbol for order in self.locked)}
        slots = self.cfg.limits.max_positions - len(taken) - len(kept)
        winner = None
        for plan in sorted(fresh, key=lambda p: (p.rank[0], -p.strength, p.rank[1])):
            if slots <= 0:
                self._result(plan, "waiting", "NO_SLOT", self._no_slot_text(plan, winner))
                continue
            if self._over_limit():
                self._result(plan, "waiting", "ORDER_LIMIT", self._limit_text())
                continue
            qty, code = size(plan)
            if qty < 1:
                share = money(self.market, buy_cost(1, plan.size_price, self.cfg.cost))
                self._result(plan, "waiting", code, explain(code, price=share))
                continue
            reserved += self._buy(plan, qty, None)
            self._result(plan, "buying", "ENTRY", plan.reason)
            slots -= 1
            winner = winner or plan

    def _same_price(self, plan: _Plan, order: PendingOrder) -> str | None:
        """걸린 매수 주문을 그대로 둘 까닭. 바꿔 내야 하면 None."""
        if (plan.kind, plan.trigger_base) != (order.kind, order.trigger_base):
            return None
        if plan.price is not None and order.price is not None:
            return self._keep_note(order, plan.price, order.price, order.price)
        return self._keep_note(order, plan.trigger, order.trigger, plan.size_price)

    def _buy(self, plan: _Plan, qty: int, old: PendingOrder | None) -> float:
        """매수 의도를 내고 잡아 둘 돈을 돌려줍니다."""
        budget = buy_cost(qty, plan.size_price, self.cfg.cost)
        self._emit(Intent("replace" if old else "place", plan.symbol, "BUY", plan.kind, qty, plan.price,
                          plan.trigger_base, plan.trigger, plan.method_id, "ENTRY", plan.reason,
                          old.local_id if old else None, plan.cap_pct, budget,
                          entry_stop_pct(self.cfg, plan.method_id), plan.method_stop))
        return budget

    def _result(self, plan: _Plan, status: str, code: str, reason: str) -> None:
        self.results[plan.symbol] = replace(self.results[plan.symbol], status=status, reason_code=code, reason=reason)

    def _no_slot_text(self, plan: _Plan, winner: _Plan | None) -> str:
        full = f"자리 {self.cfg.limits.max_positions}개가 모두 찼습니다."
        if winner is None:
            return full
        why = ("우선순위가 더 높은" if winner.rank[0] != plan.rank[0] else
               "살 이유가 더 뚜렷한" if winner.strength != plan.strength else "종목 목록에서 더 앞에 있는")
        return f"{full} {why} {winner.symbol} 종목을 골랐습니다."

    # ---- 10. 계좌 한 줄 요약
    def _account_summary(self) -> tuple[str, str]:
        if self.flags.config_error:
            return "CONFIG_INVALID", explain("CONFIG_INVALID")
        if self.flags.buy_paused:
            return "BUY_PAUSED", explain("BUY_PAUSED")
        if self.state.day_halted:
            return "DAY_HALTED", explain("DAY_HALTED")
        buying = sum(1 for r in self.results.values() if r.status == "buying")
        return account_line(buying, len(self.state.positions), len(self.listed))


COUNTED = ("ENTRY", "HOLD", "NO_SIGNAL")        # account_line 이 만드는 문장의 코드


def account_line(buying: int, held: int, listed: int) -> tuple[str, str]:
    """계좌 한 줄 요약. 판단할 때 쓰고, 화면은 판단한 뒤에 사고판 것까지 넣어 같은 문장으로 다시 셉니다."""
    if buying:
        return "ENTRY", f"매수 주문 {buying}개를 걸어 두었습니다. 가진 종목은 {held}개입니다."
    if held:
        return "HOLD", f"가진 종목 {held}개를 지켜보고 있습니다. 새로 살 종목은 없습니다."
    return "NO_SIGNAL", f"{listed}개 종목 중 지금 살 종목이 없습니다."


# ---------------------------------------------------------------- 판단을 걸린 주문으로
def accept(state: AccountState, decision: Decision) -> AccountState:
    """의도를 걸린 주문으로 바꾼 새 상태. 가상과 기법 시험이 씁니다.

    주문 이름은 (판단 시각, 종목, 방향)으로 정해집니다. 같은 판단을 다시 처리해도 이름이 같아 장부에 두 번 적히지 않습니다.
    """
    new = state.copy()
    new.last_cycle_ts = decision.ts
    if decision.halt is not None:
        new.day_halted = True
    for row in decision.symbols:
        pos = new.positions.get(row.symbol)
        if pos is not None:
            pos.stop_price, pos.stop_code = row.stop_price, row.stop_code
    for it in decision.intents:
        if it.op in ("cancel", "replace"):
            new.pending.pop(it.replaces, None)
        if it.op in ("place", "replace"):
            local_id = f"o_{decision.ts}_{it.symbol}_{it.side[0]}"
            new.pending[local_id] = PendingOrder(
                local_id, it.symbol, it.side, it.kind, it.price, it.trigger_base, it.trigger, it.qty, 0.0, decision.ts,
                it.method_id, it.reason_code, it.reason, it.cap_pct, it.budget, it.stop_pct, it.method_stop)
            new.order_times.append(decision.ts)
    return new
