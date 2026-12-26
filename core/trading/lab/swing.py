"""사팔사팔과 직접 찍기 (설계 10.2장). 체결 규칙은 가상 계좌와 같은 core/trading/fills.py 를 씁니다.

상태는 둘입니다.
  보유 : 목표가(산 가격 × (1+A%))에 닿으면 sell_ratio_pct 만큼 팝니다.
  대기 : 판 가격 × (1−B%)에 닿으면 판 돈 전부로 다시 삽니다. 일부만 판 경우 다시 살 때까지 더 팔지 않습니다.
순서를 알 수 없는 것은 불리하게 봅니다. 손절이 먼저, 산 봉에서 팔지 않고(손절은 함), 판 봉에서 다시 사지 않습니다.
그날 마지막 값에 산 봉(N일 뒤 다시 사기)은 순서를 알 수 있어, 사기 전의 저가로 손절하지 않습니다.
처음에는 시작일의 마지막 값(또는 정한 가격)에 사고, 다음 거래일 봉부터 진행합니다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

from core.trading import fills
from core.trading.config_schema import SYMBOL_RE
from core.trading.lab.metrics import (DIVIDEND_TAX_PCT, TRADE_LIMIT, Checker, check_bars, check_dividends,
                                      compare_text, day_text, fail, max_drawdown_pct, signed, thin)
from core.trading.models import Bar, Bars, Cost, PendingOrder, Position, money, round_price

MAX_YEARS = 20
MAX_5M_DAYS = 60
MAX_WORK = 300_000          # 봉 수 × 칸 수
MAX_GRID = 7
MAX_ACTIONS = 200
MAX_AMOUNT = 1_000_000_000_000
_STOP_END = "손절하고 끝냈습니다"
_UNFILLED = "아직 다시 못 샀습니다"
_EARLY_END_DAYS = 7
_DAILY_NOTE = ("일봉으로는 하루 안에서 오르내린 순서를 알 수 없어, 하루에 한 번만 사고판 것으로 계산했습니다. "
               "폭이 좁을수록 실제와 차이가 큽니다.")
_SPLIT_HINT = " 그 뒤 주식 분할이 있었다면 지금 기준으로 바꾼 가격입니다."


@dataclass(frozen=True)
class SwingPlan:
    market: str
    symbol: str
    start: str
    end: str
    bar: str = "1d"                     # "1d"(20년) | "5m"(60거래일)
    entry_price: float | None = None    # None = 그날 종가
    amount: float | None = None         # amount 와 qty 중 하나
    qty: float | None = None
    fractional: bool = True
    sell_up_pct: float = 5.0
    sell_ratio_pct: float = 100.0
    buy_down_pct: float = 5.0
    runaway: str = "wait"               # "wait" | "days" | "above_pct"
    runaway_value: float = 0.0
    stop_loss_pct: float | None = None
    after_stop: str = "end"             # "end" | "rebuy"
    cost: Cost = Cost()
    reinvest_dividends: bool = False
    dividend_tax_pct: float | None = None


@dataclass(frozen=True)
class ManualPlan:
    market: str
    symbol: str
    start: str
    end: str
    actions: tuple[dict, ...]           # [{date, side: "BUY"|"SELL", price|None, ratio_pct}]
    amount: float = 0.0                 # 처음 가진 돈
    bar: str = "1d"
    fractional: bool = True
    cost: Cost = Cost()
    reinvest_dividends: bool = False
    dividend_tax_pct: float | None = None


# ---------------------------------------------------------------- 입력
def _check_common(check: Checker, plan) -> None:
    if check.choice(plan.market, "market", "시장", ("US", "KR")):
        if not isinstance(plan.symbol, str) or not SYMBOL_RE[plan.market].fullmatch(plan.symbol):
            check.add("symbol", "종목: 종목 코드의 형식이 올바르지 않습니다.")
    check.period(plan.start, plan.end, MAX_YEARS)
    check.choice(plan.bar, "bar", "봉 길이", ("1d", "5m"))
    check.flag(plan.fractional, "fractional", "소수점 매수")
    check.flag(plan.reinvest_dividends, "reinvest_dividends", "배당 다시 사기")
    check.cost(plan.cost)
    if plan.dividend_tax_pct is not None:
        check.number(plan.dividend_tax_pct, "dividend_tax_pct", "배당 세율", 0, 50)


def check_plan(plan: SwingPlan) -> None:
    check = Checker()
    _check_common(check, plan)
    if (plan.amount is None) == (plan.qty is None):
        check.add("amount", "처음 살 금액과 수량 중 하나만 적어 주세요.")
    elif plan.amount is not None:
        check.number(plan.amount, "amount", "처음 살 금액", 0, MAX_AMOUNT, low_open=True)
    elif check.number(plan.qty, "qty", "처음 살 수량", 0, MAX_AMOUNT, low_open=True):
        if plan.fractional is False and plan.qty != int(plan.qty):
            check.add("qty", "처음 살 수량: 소수점 매수를 끄면 정수로 적어 주세요.")
    if plan.entry_price is not None:
        check.number(plan.entry_price, "entry_price", "처음 산 가격", 0, MAX_AMOUNT, low_open=True)
    check.number(plan.sell_up_pct, "sell_up_pct", "오르면 팔 폭", 0.5, 100)
    check.number(plan.sell_ratio_pct, "sell_ratio_pct", "한 번에 팔 비율", 10, 100)
    check.number(plan.buy_down_pct, "buy_down_pct", "내리면 다시 살 폭", 0.5, 50)
    if check.choice(plan.runaway, "runaway", "못 사고 오를 때", ("wait", "days", "above_pct")):
        if plan.runaway == "days":
            if check.number(plan.runaway_value, "runaway_value", "기다릴 날", 1, 250) and plan.runaway_value % 1:
                check.add("runaway_value", "기다릴 날: 정수로 적어 주세요.")
        elif plan.runaway == "above_pct":
            check.number(plan.runaway_value, "runaway_value", "따라 살 폭", 1, 100)
    if plan.stop_loss_pct is not None:
        check.number(plan.stop_loss_pct, "stop_loss_pct", "손절 폭", 0.1, 90)
    check.choice(plan.after_stop, "after_stop", "손절한 뒤", ("end", "rebuy"))
    check.done()


@dataclass
class _Data:
    """기간 안의 봉을 파이썬 목록으로 꺼낸 것(반복 계산이 빠릅니다)."""
    t: list
    o: list
    h: list
    l: list
    c: list
    v: list
    day: list                   # 'YYYY-MM-DD'
    day_index: list             # 0부터 센 거래일 번호
    source: str

    def bar(self, i: int) -> Bar:
        return Bar(self.t[i], self.o[i], self.h[i], self.l[i], self.c[i], self.v[i])

    def cut(self, first: int, stop: int) -> "_Data":
        base = self.day_index[first]
        return _Data(*(getattr(self, k)[first:stop] for k in ("t", "o", "h", "l", "c", "v", "day")),
                     [d - base for d in self.day_index[first:stop]], self.source)


def _load(plan, bars: Bars, dividends, notes: list[str]) -> tuple[_Data, dict[str, float]]:
    check_bars(bars, "bars", plan.symbol)
    columns = {k: getattr(bars, k).tolist() for k in ("t", "o", "h", "l", "c", "v", "day")}
    names: dict[int, str] = {}
    keep, days = [], []
    for i, number in enumerate(columns["day"]):
        name = names.get(number)
        if name is None:
            name = names[number] = day_text(number)
        if plan.start <= name <= plan.end:
            keep.append(i)
            days.append(name)
    if not keep:
        fail("start", "고른 기간에 시세가 없습니다. 기간을 바꿔 주세요.")
    index, count = [], -1
    for i, name in enumerate(days):
        count += i == 0 or name != days[i - 1]
        index.append(count)
    if count < 1:
        fail("end", "거래일이 이틀은 있어야 계산할 수 있습니다. 기간을 늘려 주세요.")
    if plan.bar == "5m" and count + 1 > MAX_5M_DAYS:
        fail("start", f"5분봉은 {MAX_5M_DAYS}거래일까지만 계산합니다. 지금은 {count + 1}거래일입니다.")
    data = _Data(*([columns[k][i] for i in keep] for k in ("t", "o", "h", "l", "c", "v")), days, index, bars.source)

    rows = check_dividends(dividends, "dividends")
    if dividends is None:
        notes.append("배당 자료를 받지 못해 배당은 0으로 계산했습니다.")
    held: dict[str, float] = {}
    trading = sorted(set(days))
    for day, amount in rows:
        if days[0] < day <= days[-1]:
            when = next(d for d in trading if d >= day)     # 배당락일이 휴장이면 다음 거래일
            held[when] = held.get(when, 0.0) + amount
    if (len(trading) < 60 and plan.bar == "1d"):
        notes.append(f"기간이 {len(trading)}거래일로 짧아 우연한 결과일 수 있습니다.")
    if days[0] > plan.start:
        notes.append(f"시작일에는 시세가 없어 {days[0]}에 시작했습니다.")
    if (date.fromisoformat(plan.end) - date.fromisoformat(days[-1])).days > _EARLY_END_DAYS:
        notes.append(f"{plan.symbol} 시세는 {days[-1]}까지만 있어 그날 값으로 계산했습니다.")
    return data, held


# ---------------------------------------------------------------- 계좌
class _Book:
    """돈과 수량, 매매 기록. record=False 면 결과 숫자만 셉니다(간격표)."""

    def __init__(self, plan, data: _Data, dividends: dict[str, float], record: bool):
        self.plan, self.data, self.record = plan, data, record
        self.market, self.cost = plan.market, plan.cost
        self.cash = self.div_cash = self.qty = self.avg = self.fees = self.dividends = 0.0
        self.hold_qty = self.hold_cash = self.hold_div_cash = self.invested = 0.0
        self.div_by_day = dividends
        tax = DIVIDEND_TAX_PCT[plan.market] if plan.dividend_tax_pct is None else plan.dividend_tax_pct
        self.keep_rate = 1.0 - tax / 100.0
        self.trades: list[dict] = []
        self.cycles: list[dict] = []
        self.trade_count = 0
        self.idle_days = 0
        self.curve: list[dict] = []

    def buy_price(self, raw: float) -> float:
        return math.floor(raw * (1.0 + self.cost.slippage_side_pct / 100.0) * 1e6 + 1e-4) / 1e6

    def sell_price(self, raw: float) -> float:
        return round(raw * (1.0 - self.cost.slippage_side_pct / 100.0), 6)

    def affordable(self, money_in: float, price: float) -> float:
        count = money_in / (price * (1.0 + self.cost.fee_buy_pct / 100.0))
        return count if self.plan.fractional else math.floor(count + 1e-9)

    def add_trade(self, i: int, side: str, price: float, qty: float, code: str, reason: str) -> None:
        self.trade_count += 1
        if self.record and len(self.trades) < TRADE_LIMIT:
            self.trades.append({"date": self.data.day[i], "ts": self.data.t[i], "side": side, "price": price,
                                "qty": qty, "code": code, "reason": reason})

    def buy(self, i: int, qty: float, price: float, code: str, reason: str, all_cash: bool = True) -> None:
        """all_cash: 남은 현금을 모두 써서 산 것인지."""
        fee = qty * price * self.cost.fee_buy_pct / 100.0
        self.cash -= qty * price + fee
        if abs(self.cash) < 1e-7:
            self.cash = 0.0
        self.avg = (self.avg * self.qty + price * qty) / (self.qty + qty)
        self.qty += qty
        self.fees += fee
        self.add_trade(i, "BUY", price, qty, code, reason)
        self.close_cycle(i, qty, price, fee, all_cash)

    def sell(self, i: int, qty: float, price: float, code: str, reason: str) -> None:
        amount = qty * price
        fee = amount * (self.cost.fee_sell_pct + self.cost.tax_sell_pct) / 100.0
        self.cash += amount - fee
        self.qty -= qty
        if self.qty < 1e-9:
            self.qty = self.avg = 0.0
        self.fees += fee
        self.add_trade(i, "SELL", price, qty, code, reason)
        self.cycles.append({"sell_date": self.data.day[i], "sell_price": price, "qty": qty, "cost": fee,
                            "buy_date": None, "buy_price": None, "idle_days": 0, "profit": 0.0, "result": _UNFILLED,
                            "filled": False, "_day": self.data.day_index[i], "_code": code})

    def close_cycle(self, i: int, bought: float, price: float, fee: float, all_cash: bool) -> None:
        """이번에 산 것으로 끝난 회차를 적습니다.

        남은 현금을 모두 썼으면 못 산 회차를 모두 마칩니다. 그렇지 않으면 먼저 판 것부터 산 수량만큼만 짝짓고,
        한 묶음의 일부만 샀으면 '다시 산 부분'과 '아직 못 산 부분'으로 나눕니다. 판 수량보다 더 산 몫은 넣지 않습니다.
        """
        if all_cash:
            unfilled = [c for c in self.cycles if not c["filled"]]
            base = sum(c["qty"] for c in unfilled)
            if isinstance(self.plan, ManualPlan):
                base = max(base, bought)        # 더 산 몫의 수수료는 회차에 넣지 않습니다
            for cycle in unfilled:
                self._fill_cycle(cycle, i, price, fee * cycle["qty"] / base)
            return
        left, n = bought, 0
        while n < len(self.cycles) and left > 1e-9:
            cycle = self.cycles[n]
            n += 1
            if cycle["filled"]:
                continue
            if cycle["qty"] - left > 1e-9:
                part = left / cycle["qty"]
                rest = dict(cycle, qty=cycle["qty"] - left, cost=cycle["cost"] * (1.0 - part))
                cycle.update(qty=left, cost=cycle["cost"] * part)
                self.cycles.insert(n, rest)
            self._fill_cycle(cycle, i, price, fee * cycle["qty"] / bought)
            left -= cycle["qty"]

    def _fill_cycle(self, cycle: dict, i: int, price: float, buy_fee: float) -> None:
        profit = cycle["qty"] * (cycle["sell_price"] - price) - cycle["cost"] - buy_fee
        cycle.update(buy_date=self.data.day[i], buy_price=price, cost=cycle["cost"] + buy_fee, filled=True,
                     profit=profit, idle_days=self.data.day_index[i] - cycle["_day"],
                     result=f"보유보다 {signed(self.market, profit)}")

    def waiting(self) -> bool:
        return bool(self.cycles) and not self.cycles[-1]["filled"]

    def open_day(self, i: int) -> None:
        """배당. 배당락일 전부터 가진 수량에 줍니다."""
        per_share = self.div_by_day.get(self.data.day[i])
        if not per_share:
            return
        got, hold_got = self.qty * per_share * self.keep_rate, self.hold_qty * per_share * self.keep_rate
        self.dividends += got
        self.div_cash += got
        self.hold_div_cash += hold_got

    def reinvest(self, i: int) -> None:
        """받은 배당으로 그날 마지막 값에 더 삽니다(전략과 그냥 보유 모두).

        모두 팔고 기다리는 동안에는 사지 않고, 다시 산 날에 삽니다. 조금이라도 사 두면 그 주식의 손절이
        다음에 살 기준 가격을 바꿔 버립니다. 소수점으로 살 때 계산 오차로 남는 돈도 0으로 맞춥니다.
        """
        price, whole = self.buy_price(self.data.c[i]), not self.plan.fractional
        count = self.affordable(self.div_cash, price) if self.qty > 0 else 0
        if count > 0:
            fee = count * price * self.cost.fee_buy_pct / 100.0
            self.div_cash = max(self.div_cash - count * price - fee, 0.0) if whole else 0.0
            self.avg = (self.avg * self.qty + price * count) / (self.qty + count)
            self.qty += count
            self.fees += fee
            self.add_trade(i, "BUY", price, count, "DIVIDEND", "받은 배당으로 그날 마지막 값에 더 샀습니다.")
        count = self.affordable(self.hold_div_cash, price)
        if count > 0:
            self.hold_qty += count
            spent = count * price * (1.0 + self.cost.fee_buy_pct / 100.0)
            self.hold_div_cash = max(self.hold_div_cash - spent, 0.0) if whole else 0.0

    def value(self, close: float) -> float:
        return self.qty * close + self.cash + self.div_cash

    def hold_value(self, close: float) -> float:
        return self.hold_qty * close + self.hold_cash + self.hold_div_cash

    def close_day(self, i: int) -> None:
        if self.plan.reinvest_dividends and (self.div_cash > 0 or self.hold_div_cash > 0):
            self.reinvest(i)
        if self.waiting():
            self.idle_days += 1
        if self.record:
            close = self.data.c[i]
            self.curve.append({"d": self.data.day[i], "value": self.value(close), "hold": self.hold_value(close)})


# ---------------------------------------------------------------- 문장
def _pct(value: float) -> str:
    return f"{value:g}%"


def _sell_text(plan: SwingPlan, book: _Book, base: float, target: float, raw: float, price: float,
               qty: float, held: float) -> str:
    market = book.market
    text = (f"산 가격 {money(market, base)}보다 {_pct(plan.sell_up_pct)} 오른 {money(market, target)}"
            f"{'' if raw == target else '에 팔려 했는데, 시작 가격이 이미 더 높아 ' + money(market, raw)}에 팔았습니다.")
    if plan.sell_ratio_pct < 100:
        if not plan.fractional:
            text += f" 가진 {held:,.0f}주 가운데 {qty:,.0f}주를 팔았습니다."
        elif qty < held:
            text += f" 가진 수량의 {_pct(plan.sell_ratio_pct)}를 팔았습니다."
    return text + _slip_text(market, book.cost, price, raw)


def _slip_text(market: str, cost: Cost, price: float, raw: float) -> str:
    if money(market, price) == money(market, raw):
        return ""
    return f" (체결 오차 {_pct(cost.slippage_side_pct)}를 넣으면 {money(market, price)})"


def _rebuy_text(plan: SwingPlan, book: _Book, sold: float, target: float, raw: float, price: float) -> str:
    market = book.market
    text = (f"판 가격 {money(market, sold)}보다 {_pct(plan.buy_down_pct)} 내린 {money(market, target)}"
            f"{'' if raw == target else '에 사려 했는데, 시작 가격이 이미 더 낮아 ' + money(market, raw)}에 다시 샀습니다.")
    return text + _slip_text(market, book.cost, price, raw)


# ---------------------------------------------------------------- 사팔사팔 한 번
def _entry(plan: SwingPlan, book: _Book) -> int:
    """처음 사고, 진행을 시작할 봉 번호를 돌려줍니다."""
    data = book.data
    last = 0
    while last + 1 < len(data.t) and data.day_index[last + 1] == 0:
        last += 1
    raw = data.c[last]
    if plan.entry_price is not None:
        low, high = min(data.l[:last + 1]), max(data.h[:last + 1])
        if not low <= plan.entry_price <= high:
            fail("entry_price", f"처음 산 가격: {data.day[0]}에 거래된 가격은 {money(plan.market, low)}~"
                                f"{money(plan.market, high)}입니다. 그 안에서 적어 주세요." + _SPLIT_HINT)
        raw = plan.entry_price
    price = book.buy_price(raw)
    unit = price * (1.0 + plan.cost.fee_buy_pct / 100.0)
    if plan.amount is not None:
        qty = book.affordable(plan.amount, price)
        capital = plan.amount
    else:
        qty = plan.qty
        capital = qty * unit
    if qty <= 0:
        fail("amount", f"처음 살 금액이 1주 값({money(plan.market, unit)})보다 적습니다.")
    book.cash = book.invested = capital
    how = "정한 가격" if plan.entry_price is not None else "그날 마지막 값"
    book.buy(last, qty, price, "ENTRY",
             f"{data.day[0]} {how} {money(plan.market, raw)}에 샀습니다." + _slip_text(plan.market, plan.cost, price, raw))
    book.hold_qty, book.hold_cash = book.qty, book.cash
    book.close_day(last)
    return last + 1


def _run(plan: SwingPlan, data: _Data, dividends: dict[str, float], record: bool) -> _Book:
    book = _Book(plan, data, dividends, record)
    start = _entry(plan, book)
    market, cost = plan.market, plan.cost
    ratio = plan.sell_ratio_pct / 100.0
    last_buy = book.avg                 # "산 가격": 목표가의 기준. 손절은 평균 단가 기준
    ended = False
    target = stop = limit = chase = None
    stale = True                        # 상태가 바뀌어 걸어 둘 가격을 다시 정해야 함
    o, h, l, v, day_index = data.o, data.h, data.l, data.v, data.day_index
    end = len(data.t)

    for i in range(start, end):
        first_of_day = day_index[i] != day_index[i - 1]
        last_of_day = i + 1 == end or day_index[i + 1] != day_index[i]
        if first_of_day:
            book.open_day(i)
            stale = True
        if stale:
            stale = False
            waiting = book.waiting()
            target = stop = limit = chase = None
            if book.qty > 0 and plan.stop_loss_pct is not None:
                stop = round_price(market, book.avg * (1.0 - plan.stop_loss_pct / 100.0), "SELL")
            if book.qty > 0 and not waiting:
                target = round_price(market, last_buy * (1.0 + plan.sell_up_pct / 100.0), "SELL")
            if waiting and not ended:
                sold = book.cycles[-1]["sell_price"]
                limit = round_price(market, sold * (1.0 - plan.buy_down_pct / 100.0), "BUY")
                if plan.runaway == "above_pct":
                    chase = round_price(market, sold * (1.0 + plan.runaway_value / 100.0), "SELL")

        if v[i] > 0:
            stopped_today = (book.cycles and book.cycles[-1]["_code"] == "STOP_LOSS"
                             and book.cycles[-1]["_day"] == day_index[i])
            due = (limit is not None and plan.runaway == "days" and last_of_day
                   and day_index[i] - book.cycles[-1]["_day"] >= plan.runaway_value)
            # 1. 가진 주식: 손절이 먼저, 그다음 목표가. 닿을 수 있는 봉에서만 체결을 계산합니다
            if (stop is not None and l[i] <= stop) or (target is not None and h[i] >= target):
                done = _sell_side(plan, book, i, target, stop, last_buy, ratio)
                if done:
                    stale = True
                    if done == "STOP_LOSS" and plan.after_stop == "end":
                        ended = True
                        book.cycles[-1]["result"] = _STOP_END
                    if last_of_day:
                        book.close_day(i)
                    continue
            # 2. 다시 사기 (손절한 날에는 다시 사지 않습니다)
            if limit is not None and not stopped_today and (
                    l[i] <= limit or (chase is not None and h[i] >= chase) or due):
                raw, text, at_close = _rebuy_raw(plan, book, i, limit, chase, due)
                if raw is not None:
                    price = book.buy_price(raw)
                    qty = book.affordable(book.cash, price)
                    if qty > 0:
                        book.buy(i, qty, price, "ENTRY", text(price))
                        last_buy = price
                        stale = True
                        # 산 봉에서도 손절은 봅니다. 마지막 값에 산 것은 그 뒤의 가격이 없어 보지 않습니다
                        if plan.stop_loss_pct is not None and not at_close:
                            line = round_price(market, book.avg * (1.0 - plan.stop_loss_pct / 100.0), "SELL")
                            if l[i] <= line:
                                _stop_out(plan, book, i, min(raw, line), line)
                                if plan.after_stop == "end":
                                    ended = True
                                    book.cycles[-1]["result"] = _STOP_END
        if last_of_day:
            book.close_day(i)
    return book


def _stop_out(plan: SwingPlan, book: _Book, i: int, raw: float, stop: float) -> None:
    price = book.sell_price(raw)
    reason = (f"평균 산 가격 {money(book.market, book.avg)}보다 {_pct(plan.stop_loss_pct)} 내려 "
              f"{money(book.market, stop)}에서 손절했습니다.")
    if raw != stop:
        reason += f" 시작 가격이 이미 더 낮아 {money(book.market, raw)}에 팔았습니다."
    book.sell(i, book.qty, price, "STOP_LOSS", reason + _slip_text(book.market, book.cost, price, raw))


def _sell_side(plan, book: _Book, i: int, target, stop, last_buy: float, ratio: float) -> str | None:
    """fills 의 보유 중 규칙으로 손절·목표가를 확인합니다. 팔았으면 사유 코드."""
    orders = [] if target is None else [PendingOrder(
        "s", plan.symbol, "SELL", "limit", target, "price", 0.0, book.qty, 0.0, 0, "swing_repeat", "METHOD_EXIT")]
    pos = Position(plan.symbol, book.qty, book.avg, 0, "", "swing_repeat", None, book.avg,
                   stop_price=stop, stop_code="STOP_LOSS" if stop is not None else None)
    found = fills.step_symbol(book.data.bar(i), pos, orders, None, book.cost, plan.market)
    if not found:
        return None
    bar = book.data.bar(i)
    if found[0].reason_code == "STOP_LOSS":
        _stop_out(plan, book, i, min(bar.o, stop), stop)
        return "STOP_LOSS"
    raw = max(bar.o, target)
    qty = held = book.qty
    if ratio < 1.0:
        qty = held * ratio if plan.fractional else math.floor(held * ratio + 1e-9)
        if qty <= 0:
            qty = min(1.0, held)        # 비율이 1주보다 작으면 1주만 팝니다
    price = found[0].price
    book.sell(i, qty, price, "METHOD_EXIT", _sell_text(plan, book, last_buy, target, raw, price, qty, held))
    return "METHOD_EXIT"


def _rebuy_raw(plan: SwingPlan, book: _Book, i: int, limit: float, chase, due: bool):
    """(미끄러짐 전 가격, 문장 만드는 함수, 마지막 값에 샀는지). 순서를 모르면 더 비싸게 산 것으로 봅니다."""
    bar, market = book.data.bar(i), book.market
    sold = book.cycles[-1]["sell_price"]

    def limit_text(raw):
        return lambda price: _rebuy_text(plan, book, sold, limit, raw, price)

    def chase_text(raw):
        def text(price):
            out = (f"판 가격 {money(market, sold)}보다 {_pct(plan.runaway_value)} 오른 {money(market, chase)}"
                   f"{'' if raw == chase else '을 지나 시작한 ' + money(market, raw)}에 따라 다시 샀습니다.")
            return out + _slip_text(market, book.cost, price, raw)
        return text

    if bar.o <= limit:
        return bar.o, limit_text(bar.o), False
    if chase is not None and bar.h >= chase:
        raw = max(bar.o, chase)
        return raw, chase_text(raw), False
    if bar.l <= limit * (1.0 - book.cost.limit_fill_buffer_pct / 100.0):
        return limit, limit_text(limit), False
    if due:
        def text(price):
            return (f"판 뒤 거래일로 {int(plan.runaway_value)}일이 지나 그날 마지막 값 {money(market, bar.c)}에 "
                    "다시 샀습니다.") + _slip_text(market, book.cost, price, bar.c)
        return bar.c, text, True
    return None, None, False


# ---------------------------------------------------------------- 결과
def _result(book: _Book, name: str, notes: list[str], kind: str) -> dict:
    data, market = book.data, book.market
    close = data.c[-1]
    final, hold = book.value(close), book.hold_value(close)
    cycles, missed, avoided = [], 0.0, 0.0
    for cycle in book.cycles:
        row = {k: v for k, v in cycle.items() if not k.startswith("_")}
        if not cycle["filled"]:
            row["idle_days"] = data.day_index[-1] - cycle["_day"]
            row["profit"] = cycle["qty"] * (cycle["sell_price"] - close) - cycle["cost"]
        moved = cycle["qty"] * ((cycle["buy_price"] if cycle["filled"] else close) - cycle["sell_price"])
        missed += max(moved, 0.0)
        avoided += max(-moved, 0.0)
        cycles.append(row)

    if not book.waiting():
        state = "holding"
    elif book.cycles[-1]["result"] == _STOP_END:
        state = "ended"
    else:
        state = "partial" if book.qty > 0 else "waiting"
    if state == "ended":
        for row in cycles:
            if not row["filled"]:
                row["result"] = _STOP_END

    invested = book.invested
    headline = (f"처음 돈 {money(market, invested)}, 마지막 금액 {money(market, final)}입니다. "
                f"그냥 들고 있었다면 {money(market, hold)}입니다. "
                f"{compare_text(market, name, final, hold, invested)}")
    if state in ("waiting", "partial"):
        headline += " 마지막에 판 것은 아직 다시 못 샀습니다."
    elif state == "ended":
        headline += " 손절한 뒤에는 다시 사지 않았습니다."

    days = data.day_index[-1] + 1
    if book.trade_count > TRADE_LIMIT:
        notes.append(f"매매 {book.trade_count:,}건 가운데 앞의 {TRADE_LIMIT:,}건만 보여 줍니다.")
    sell_rate = (book.cost.fee_sell_pct + book.cost.tax_sell_pct) / 100.0
    return {
        "kind": kind, "headline": headline, "notes": notes, "market": market, "symbol": book.plan.symbol,
        "invested": invested, "final_value": final, "hold_value": hold, "diff": final - hold,
        "return_pct": (final / invested - 1.0) * 100.0, "hold_return_pct": (hold / invested - 1.0) * 100.0,
        "final_if_sold": final - book.qty * close * sell_rate,
        "hold_if_sold": hold - book.hold_qty * close * sell_rate,
        "qty": book.qty, "cash": book.cash, "state": state, "fees": book.fees, "dividends": book.dividends,
        "idle_days": book.idle_days, "idle_pct": book.idle_days / days * 100.0, "missed_rise": missed,
        "avoided_fall": avoided,
        "max_drawdown_pct": max_drawdown_pct([p["value"] for p in book.curve]),
        "hold_max_drawdown_pct": max_drawdown_pct([p["hold"] for p in book.curve]),
        "trades": book.trades, "trades_truncated": book.trade_count > TRADE_LIMIT,
        "cycles": cycles[:TRADE_LIMIT], "curve": thin(book.curve),
        "data": {"source": data.source, "first": data.day[0], "last": data.day[-1], "bars": len(data.t), "days": days},
    }


def _check_work(bars: int, cells: int) -> None:
    if bars * cells > MAX_WORK:
        fit_cells = MAX_WORK // bars
        advice = f"칸을 {fit_cells}개 이하로 줄이거나 " if fit_cells >= 1 else ""
        fail("start", f"계산할 양이 상한을 넘습니다(봉 {bars:,}개 × {cells}칸 > {MAX_WORK:,}). "
                      f"{advice}기간을 봉 {MAX_WORK // cells:,}개 이하로 줄여 주세요.")


def run_swing(plan: SwingPlan, bars: Bars, dividends=None) -> dict:
    """사팔사팔 한 번. dividends: [(배당락일, 1주 배당)], 받지 못했으면 None."""
    check_plan(plan)
    notes: list[str] = []
    data, held = _load(plan, bars, dividends, notes)
    _check_work(len(data.t), 1)
    if plan.bar == "1d":
        notes.append(_DAILY_NOTE)
    return _result(_run(plan, data, held, True), "사팔사팔이", notes, "swing")


# ---------------------------------------------------------------- 간격표
def run_grid(plan: SwingPlan, bars: Bars, dividends=None, ups: list[float] | None = None,
             downs: list[float] | None = None) -> dict:
    """팔 폭(ups) × 다시 살 폭(downs) 칸마다 '그냥 보유'와의 차이."""
    from dataclasses import replace
    check = Checker()
    for name, values, low, high, label in (("ups", ups, 0.5, 100, "팔 폭"), ("downs", downs, 0.5, 50, "다시 살 폭")):
        if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_GRID:
            check.add(name, f"{label}: 1~{MAX_GRID}개를 골라 주세요.")
            continue
        fine = [check.number(x, f"{name}.{n}", label, low, high) for n, x in enumerate(values)]
        if all(fine) and len(set(values)) != len(values):
            check.add(name, f"{label}: 같은 값이 두 번 들어 있습니다.")
    check.done()
    ups, downs = list(ups), list(downs)
    plan = replace(plan, sell_up_pct=ups[0], buy_down_pct=downs[0])
    check_plan(plan)
    notes: list[str] = []
    data, held = _load(plan, bars, dividends, notes)
    _check_work(len(data.t), len(ups) * len(downs))
    if plan.bar == "1d":
        notes.append(_DAILY_NOTE)
    never_sold: set[tuple[float, float]] = set()       # 전체 기간에 한 번도 팔지 않은 칸

    def table(part: _Data, the_plan: SwingPlan) -> list[list[dict]]:
        close = part.c[-1]
        rows = []
        for up in ups:
            row = []
            for down in downs:
                book = _run(replace(the_plan, sell_up_pct=up, buy_down_pct=down), part, held, False)
                final, hold = book.value(close), book.hold_value(close)
                if part is data and not book.cycles:
                    never_sold.add((up, down))
                row.append({"up": up, "down": down, "final_value": final, "hold_value": hold, "diff": final - hold,
                            "diff_pct": (final - hold) / book.invested * 100.0, "trades": book.trade_count})
            rows.append(row)
        return rows

    cells = table(data, plan)
    flat = [c for row in cells for c in row]
    best = max(flat, key=lambda c: c["diff"])
    days = data.day_index[-1] + 1
    split = None
    if days >= 4:
        middle = data.day_index.index(days // 2)
        # 직접 적은 처음 가격은 첫날에만 맞으므로, 두 토막은 각각 첫날 마지막 값에 삽니다
        half_plan = replace(plan, entry_price=None)
        early = [c for row in table(data.cut(0, middle), half_plan) for c in row]
        late = [c for row in table(data.cut(middle, len(data.t)), half_plan) for c in row]
        winner = max(range(len(early)), key=lambda n: early[n]["diff"])
        rank = 1 + sum(1 for c in late if c["diff"] > late[winner]["diff"] + 1e-9)
        split = {"first_half_best": {"up": early[winner]["up"], "down": early[winner]["down"]},
                 "rank_in_second_half": rank, "total_cells": len(late),
                 "first_half_diff": early[winner]["diff"], "second_half_diff": late[winner]["diff"],
                 "text": f"앞 절반에서 1등이던 칸(팔 폭 {early[winner]['up']:g}%, 다시 살 폭 {early[winner]['down']:g}%)은 "
                         f"뒤 절반에서 {len(late)}칸 중 {rank}등이었습니다."}
    else:
        notes.append("기간이 짧아 앞뒤 절반 비교는 하지 않았습니다.")

    zero = 0.5 if plan.market == "KR" else 0.005       # 화면에 0원·0.00달러로 보이는 폭
    cell = f"팔 폭 {best['up']:g}%, 다시 살 폭 {best['down']:g}%"
    if best["diff"] >= zero:
        headline = f"표에서 제일 좋은 칸은 {cell}로, 그냥 들고 있었을 때보다 {signed(plan.market, best['diff'])}입니다."
    else:
        headline = "어느 칸도 그냥 들고 있는 것보다 낫지 않았습니다."
        same = best["diff"] > -zero
        if not (same and (best["up"], best["down"]) in never_sold):
            headline += f" 가장 덜 뒤진 칸은 {cell}로 {signed(plan.market, 0.0 if same else best['diff'])}입니다."
    if split:
        headline += " " + split["text"]
    return {"kind": "grid", "headline": headline, "notes": notes, "market": plan.market, "symbol": plan.symbol,
            "ups": ups, "downs": downs, "cells": cells, "best": {"up": best["up"], "down": best["down"],
                                                                "diff": best["diff"]},
            "split": split, "total_cells": len(flat),
            "warning": "표에서 제일 좋은 칸은 지난 가격에 맞춘 값입니다. 앞으로도 좋다는 뜻이 아닙니다."}


# ---------------------------------------------------------------- 직접 찍기
def check_manual(plan: ManualPlan) -> None:
    check = Checker()
    _check_common(check, plan)
    check.number(plan.amount, "amount", "처음 가진 돈", 0, MAX_AMOUNT, low_open=True)
    if not isinstance(plan.actions, (list, tuple)) or not 1 <= len(plan.actions) <= MAX_ACTIONS:
        check.add("actions", f"사고판 기록: 1~{MAX_ACTIONS}개를 적어 주세요.")
        check.done()
    previous = ""
    for n, action in enumerate(plan.actions):
        here, name = f"actions.{n}", f"{n + 1}번째 기록"
        if not isinstance(action, dict) or set(action) - {"date", "side", "price", "ratio_pct"}:
            check.add(here, f"{name}: 날짜, 사기/팔기, 가격, 비율만 적어 주세요.")
            continue
        if check.day(action.get("date"), f"{here}.date", name):
            if action["date"] < previous:
                check.add(f"{here}.date", f"{name}: 날짜 순서대로 적어 주세요.")
            previous = action["date"]
        check.choice(action.get("side"), f"{here}.side", f"{name} 사기/팔기", ("BUY", "SELL"))
        if action.get("price") is not None:
            check.number(action["price"], f"{here}.price", f"{name} 가격", 0, MAX_AMOUNT, low_open=True)
        check.number(action.get("ratio_pct"), f"{here}.ratio_pct", f"{name} 비율", 0, 100, low_open=True)
    first = plan.actions[0]
    if isinstance(first, dict) and first.get("side") == "SELL":
        check.add("actions.0.side", "첫 기록은 '사기'여야 합니다.")
    check.done()


def run_manual(plan: ManualPlan, bars: Bars, dividends=None) -> dict:
    """직접 고른 날·가격에 사고팝니다. 살 때 비율은 남은 현금의, 팔 때는 가진 수량의 비율입니다.

    가격을 비우면 그날 마지막 값입니다. 비교 대상은 첫 번째에 산 수량을 그대로 들고 간 경우입니다.
    """
    check_manual(plan)
    notes: list[str] = []
    data, held = _load(plan, bars, dividends, notes)
    _check_work(len(data.t), 1)
    spans: dict[str, list[int]] = {}
    for i, day in enumerate(data.day):
        spans.setdefault(day, [i, i])[1] = i
    by_day: dict[str, list[tuple[int, dict]]] = {}
    for n, action in enumerate(plan.actions):
        day = action["date"]
        if day not in spans:
            fail(f"actions.{n}.date", f"{n + 1}번째 기록: {day}에는 거래가 없었거나 고른 기간 밖입니다.")
        by_day.setdefault(day, []).append((n, action))

    book = _Book(plan, data, held, True)
    book.cash = book.invested = plan.amount
    market = plan.market
    for day, (first, last) in spans.items():
        book.open_day(first)
        for n, action in by_day.get(day, []):
            low, high = min(data.l[first:last + 1]), max(data.h[first:last + 1])
            raw = data.c[last] if action.get("price") is None else action["price"]
            if not low - 1e-9 <= raw <= high + 1e-9:
                fail(f"actions.{n}.price", f"{n + 1}번째 기록: {day}에 거래된 가격은 {money(market, low)}~"
                                           f"{money(market, high)}입니다. 그 안에서 적어 주세요." + _SPLIT_HINT)
            ratio = action["ratio_pct"] / 100.0
            how = "그날 마지막 값" if action.get("price") is None else "직접 정한"
            if action["side"] == "BUY":
                price = book.buy_price(raw)
                qty = book.affordable(book.cash * ratio, price)
                if qty <= 0 or book.cash < 1e-6:
                    fail(f"actions.{n}.ratio_pct", f"{n + 1}번째 기록: 살 돈이 모자랍니다.")
                book.buy(last, qty, price, "USER_BUY",
                         f"{how} {money(market, raw)}에 샀습니다." + _slip_text(market, plan.cost, price, raw),
                         all_cash=ratio >= 1.0)
            else:
                qty = book.qty * ratio
                if not plan.fractional:
                    qty = math.floor(qty + 1e-9)
                if qty <= 0:
                    fail(f"actions.{n}.ratio_pct", f"{n + 1}번째 기록: 팔 수 있는 주식이 없습니다.")
                price = book.sell_price(raw)
                book.sell(last, qty, price, "USER_SELL",
                          f"{how} {money(market, raw)}에 팔았습니다." + _slip_text(market, plan.cost, price, raw))
            if n == 0:
                book.hold_qty, book.hold_cash = book.qty, book.cash
        if not book.trade_count:
            continue
        book.close_day(last)
    return _result(book, "직접 사고판 쪽이", notes, "manual")
