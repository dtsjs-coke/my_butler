"""기법 시험: 계좌 설정을 지난 시세에 그대로 돌려 봅니다 (설계 10.3장, ADR-0025).

판단과 체결은 가상 계좌와 같은 함수(engine.begin_day·decide·accept, fills.step_account)를 씁니다. 여기에 매매 조건을 넣지 않습니다.
시각마다: 그 시각 앞까지 마감된 봉으로 판단 → 그 시각에 시작하는 봉으로 체결. 앞날의 봉은 판단에 들어가지 않습니다.

- 켠 기법이 모두 일봉 기법이면 하루 한 번 장 시작에 판단하고 그날 일봉 하나로 체결합니다(uses_daily).
- 시험 시작일 앞의 봉은 지표를 준비하는 데만 쓰고, 개수는 engine.needed_bars 로 정합니다.
- 순수 계산입니다. 파일과 시계를 만지지 않습니다. 시세를 받고 자식 프로세스로 돌리는 일은 job.py 와 worker.py 가 합니다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping

import numpy as np

from core.trading import engine, fills, ledger
from core.trading.filters import FILTERS
from core.trading.indicators import SymbolCtx
from core.trading.lab.metrics import check_bars, day_text, fail, max_drawdown_pct
from core.trading.methods.base import DATA_SHORT_ID
from core.trading.methods.registry import METHODS
from core.trading.models import (BAR_SECONDS, DATA_CODES, AccountConfig, AccountState, Bar, Bars, MarketDay,
                                 MarketView, SymbolView, day_number, money)

MAX_BARS = 60_000           # 종목 수 × 시험 기간의 봉 수
CURVE_POINTS = 600
FINE_CURVE_DAYS = 5         # 이보다 짧으면 자산 곡선을 판단 봉마다 그립니다
TRADE_ROWS = 500
FEW_TRADES = 30
STALE_SEC = 900             # 새 봉이 이만큼 없으면 시세가 끊긴 것으로 봅니다(가상 실행기와 같은 기준, 설계 9.1장)

_SKIP_NAMES = {
    "NO_SIGNAL": "살 조건이 되지 않음", "FILTERED": "거르개에 걸림", "NO_SLOT": "자리가 없음", "NO_CASH": "현금이 모자람",
    "BELOW_ONE_SHARE": "한 종목에 쓸 돈으로 1주를 못 삼", "REBUY_BLOCKED": "손절한 날이라 쉼",
    "ONCE_PER_DAY": "그날 이미 한 번 삼", "ORDER_LIMIT": "주문 횟수 상한", "DAY_HALTED": "하루 손실 한도로 쉼",
    "DAILY_LOSS": "하루 손실 한도에 닿음", "DATA_SHORT": "준비할 자료가 모자람", "DATA_STALE": "시세가 끊김",
}


@dataclass(frozen=True)
class SymbolData:
    symbol: str
    daily: Bars                     # 준비 기간부터 시험 마지막 날까지의 일봉
    bars: Bars | None = None        # 판단 봉. 일봉으로 돌 때는 None


@dataclass(frozen=True)
class TestData:
    start: str                      # 사용자가 고른 기간(양 끝 포함)
    end: str
    days: tuple[MarketDay, ...]     # 시세가 있는 거래일
    symbols: tuple[SymbolData, ...]  # 계좌의 종목 목록 순서
    index: SymbolData | None = None  # 시장 방향 거르개가 보는 상품
    notes: tuple[str, ...] = field(default=())      # 시세를 받을 때 생긴 안내


def uses_daily(cfg: AccountConfig) -> bool:
    """하루 한 번 일봉으로 도는 설정인지."""
    flatten = cfg.guard("flatten")
    if flatten is not None and flatten["scope"] == "all":
        return False
    return all(METHODS[key].spec.timeframe == "daily" for key, switch in cfg.methods.items() if switch.on)


def index_symbol(cfg: AccountConfig) -> str | None:
    """시장 방향 거르개를 켰으면 그 거르개가 보는 상품."""
    switch = cfg.filters.get("market_trend")
    return switch.params["index"] if switch is not None and switch.on else None


def _span(bars: Bars, start: str, end: str) -> tuple[int, int]:
    """시험 기간에 드는 봉의 [처음, 끝) 위치."""
    return (int(np.searchsorted(bars.day, day_number(start))),
            int(np.searchsorted(bars.day, day_number(end), side="right")))


def count_bars(cfg: AccountConfig, data: TestData) -> dict[str, int]:
    """종목마다 시험 기간의 봉 수. 0이면 그 종목은 시험할 수 없습니다."""
    out = {}
    for item in data.symbols:
        first, stop = _span(item.daily if uses_daily(cfg) else item.bars, data.start, data.end)
        out[item.symbol] = stop - first
    return out


def _prepared(bars: Bars, start: str, end: str, ready: int) -> Bars:
    """준비 봉 ready 개와 시험 기간의 봉만 남깁니다."""
    first, stop = _span(bars, start, end)
    part = slice(max(0, first - ready), stop)
    return Bars(*(getattr(bars, key)[part] for key in ("t", "o", "h", "l", "c", "v", "day")), bars.source)


class _Feed:
    """종목 하나의 시세를 시각 순서대로 보여 줍니다. 아직 마감되지 않은 봉은 view 에 넣지 않습니다."""

    def __init__(self, item: SymbolData, start: str, end: str, ready: tuple[int, int], seconds: int | None):
        self.symbol, self.seconds = item.symbol, seconds            # seconds=None: 일봉으로 돎
        self.daily = _prepared(item.daily, start, end, ready[1])
        self.bars = self.daily if seconds is None else _prepared(item.bars, start, end, ready[0])
        self.cols = [getattr(self.bars, key).tolist() for key in ("t", "o", "h", "l", "c", "v")]
        self.day_numbers = self.bars.day.tolist()
        first = _span(self.bars, start, end)[0]
        self.first_day = self.day_numbers[first] if first < len(self.day_numbers) else None
        self.last_day = self.day_numbers[-1] if self.first_day is not None else None
        self.cache: dict = {}
        self.daily_cache: dict = {}
        self.next = 0                                               # 아직 마감되지 않은 첫 봉
        self.past: SymbolCtx | None = None

    def begin(self, day: MarketDay, number: int) -> None:
        self.number = number
        self.past = SymbolCtx(self.daily, int(np.searchsorted(self.daily.day, number)) - 1, day, self.daily_cache)

    def times(self, day: MarketDay) -> list[int]:
        """이 거래일의 연속 거래 시간에 시작하는 봉의 시각."""
        t = self.bars.t
        return t[np.searchsorted(t, day.open_ts):np.searchsorted(t, day.trade_end_ts)].tolist()

    def view(self, now: int, day: MarketDay, previous: int | None) -> SymbolView:
        closes = self.cols[4]
        if self.seconds is None:
            while self.next < len(closes) and self.day_numbers[self.next] < self.number:
                self.next += 1
            last = self.next - 1
            code = "DATA_SHORT" if last < 0 else (
                "DATA_STALE" if previous is not None and self.day_numbers[last] < previous else None)
            return SymbolView(None, self.past, closes[last] if last >= 0 else None, code)

        starts = self.cols[0]
        while self.next < len(starts) and starts[self.next] + self.seconds <= now:
            self.next += 1
        last = self.next - 1
        ctx = SymbolCtx(self.bars, last, day, self.cache)
        if last < 0:
            return SymbolView(ctx, self.past, self.past.c(), "DATA_SHORT")
        quiet = now - (starts[last] + self.seconds)
        stale = now - day.open_ts >= STALE_SEC and quiet > max(STALE_SEC, 3 * self.seconds)
        return SymbolView(ctx, self.past, closes[last], "DATA_STALE" if stale else None)

    def bar(self, now: int) -> Bar | None:
        """지금 시작하는 봉. 체결 계산에만 씁니다."""
        i = self.next
        if i >= len(self.day_numbers):
            return None
        if self.seconds is None:
            return Bar(now, *(col[i] for col in self.cols[1:])) if self.day_numbers[i] == self.number else None
        return Bar(*(col[i] for col in self.cols)) if self.cols[0][i] == now else None

    def closing(self, day: MarketDay) -> list[Bar]:
        """연속 거래가 끝난 뒤의 봉(국내 종가 단일가). 매매하지 않고 하루 끝 값에만 씁니다."""
        if self.seconds is None:
            return []
        first, stop = np.searchsorted(self.bars.t, day.trade_end_ts), np.searchsorted(self.bars.t, day.close_ts)
        return [Bar(*(col[i] for col in self.cols)) for i in range(first, stop)]


class _Hold:
    """그냥 보유: 종목마다 첫 봉의 시가에 같은 금액씩 삽니다(소수점 허용, 살 때 비용은 뺌)."""

    def __init__(self, cfg: AccountConfig, cash: float):
        self.share = cash / len(cfg.symbols)
        self.markup = (1.0 + cfg.cost.slippage_side_pct / 100.0) * (1.0 + cfg.cost.fee_buy_pct / 100.0)
        self.qty: dict[str, float] = {}
        self.waiting = len(cfg.symbols)

    def see(self, symbol: str, bar: Bar) -> None:
        if symbol not in self.qty and bar.v > 0:
            self.qty[symbol] = self.share / (bar.o * self.markup)
            self.waiting -= 1

    def value(self, last: Mapping[str, float]) -> float:
        return self.waiting * self.share + sum(qty * last[symbol] for symbol, qty in self.qty.items())


class _Skips:
    """사지 않은 이유의 횟수와, 준비 자료가 모자랐던 날."""

    def __init__(self):
        self.rows: dict[tuple[str, str | None], dict] = {}
        self.today: dict[tuple[str, str], list[int]] = {}           # (종목, 무엇) → [모자란 횟수, 본 횟수]
        self.short: dict[tuple[str, str], list[str]] = {}           # (종목, 무엇) → 날짜들

    def see(self, decision, opening: bool) -> None:
        """opening: 장중 판단 가운데 그날 첫 번째. 오늘 봉이 아직 없는 것이 당연해 자료 부족으로 세지 않습니다."""
        waiting = {intent.symbol for intent in decision.intents if intent.side == "BUY" and intent.op in ("keep", "replace")}
        for row in decision.symbols:
            if row.status == "holding":
                continue
            # 시세가 시작되기 전이거나 끊긴 종목도 준비 자료의 문제가 아닙니다
            quiet = opening or (row.status == "blocked" and row.reason_code in DATA_CODES)
            for key, checks in row.checks.items():
                part = key if key.startswith("method:") else "filter:" + key.rsplit(":", 1)[1]
                seen = self.today.setdefault((row.symbol, part), [0, 0])
                seen[0] += not quiet and any(check.id == DATA_SHORT_ID for check in checks)
                seen[1] += 1
            if row.status == "buying":
                if row.symbol in waiting:           # 앞서 건 주문이 아직 체결되지 않음. 예는 가장 최근 것으로 둡니다
                    order = self.rows.setdefault(("ORDER_OPEN", None), {
                        "code": "ORDER_OPEN", "filter": None, "name": "주문을 걸어 두고 기다림", "count": 0, "example": ""})
                    order.update(count=order["count"] + 1, example=f"{row.symbol}: {row.reason}")
                continue
            text = row.reason.removeprefix("사지 않음: ")
            rule = self._rule(row, text) if row.reason_code in ("FILTERED", "DATA_SHORT") else None
            found = self.rows.get((row.reason_code, rule))
            if found is None:
                name = _SKIP_NAMES.get(row.reason_code, row.reason_code)
                if rule is not None:
                    name = f"{name}: {FILTERS[rule].spec.name if rule in FILTERS else '장 마감 전 정리'}"
                found = self.rows[(row.reason_code, rule)] = {"code": row.reason_code, "filter": rule, "name": name,
                                                              "count": 0, "example": f"{row.symbol}: {text}"}
            found["count"] += 1

    @staticmethod
    def _rule(row, text: str) -> str | None:
        """막은 거르개. 거르개가 아니라 장 마감 전 정리 때문에 막혔으면 "flatten"."""
        for key, checks in row.checks.items():
            if key.startswith("filter:") and any(not check.ok and check.note == text for check in checks):
                return key.rsplit(":", 1)[1]
        return "flatten" if row.reason_code == "FILTERED" else None

    def end_day(self, date: str) -> None:
        # 그날 판단의 절반 넘게 모자랐을 때만 셉니다
        for key, (short, total) in self.today.items():
            if short * 2 > total:
                self.short.setdefault(key, []).append(date)
        self.today = {}

    def notes(self) -> list[str]:
        same: dict[tuple, list[str]] = {}
        for (symbol, part), dates in self.short.items():
            kind, name = part.split(":", 1)
            title = f"'{METHODS[name].spec.name}' 기법" if kind == "method" else f"'{FILTERS[name].spec.name}' 거르개"
            same.setdefault((title, dates[0], dates[-1], len(dates)), []).append(symbol)
        return [f"{', '.join(symbols)}: {title}에 쓸 준비 자료가 모자라 {first}~{last} 가운데 {count}거래일은 이 때문에 사지 않았습니다."
                for (title, first, last, count), symbols in same.items()]


class _Book:
    """체결을 장부와 거래 목록으로."""

    def __init__(self, cfg: AccountConfig, cash: float, ts: int):
        self.slip = cfg.cost.slippage_side_pct / 100.0
        self.events: list[dict] = [{"ts": ts, "type": "open", "cash": cash}]
        self.state = ledger.replay(self.events)
        self.open: dict[str, dict] = {}
        self.closed: list[dict] = []
        self.slippage = 0.0
        self._bought: dict[str, tuple[int, float]] = {}             # 종목 → (산 거래일 순서, 들인 돈)

    def add(self, fill: fills.Fill, day: MarketDay, number: int) -> None:
        event = ledger.fill_event(fill, day.date)
        before = self.state.realized_pnl
        self.events.append(event)
        self.state = ledger.apply(self.state, event)
        raw = fill.price / (1.0 + self.slip if fill.side == "BUY" else 1.0 - self.slip)
        self.slippage += abs(fill.price - raw) * fill.qty
        if fill.side == "BUY":
            self.open[fill.symbol] = {
                "symbol": fill.symbol, "method": fill.method_id, "buy_ts": fill.ts, "buy_price": fill.price,
                "buy_reason": fill.reason, "qty": fill.qty, "sell_ts": None, "sell_price": None, "reason_code": None, "reason": None,
                "pnl": 0.0, "pnl_pct": 0.0, "days": 0, "open": True}
            self._bought[fill.symbol] = (number, fill.qty * fill.price + fill.fee)
            return
        row = self.open.pop(fill.symbol)
        row.update(sell_ts=fill.ts, sell_price=fill.price, reason_code=fill.reason_code, reason=fill.reason, open=False)
        self._result(row, self.state.realized_pnl - before, number)
        self.closed.append(row)

    def _result(self, row: dict, pnl: float, number: int) -> None:
        bought, spent = self._bought[row["symbol"]]
        row.update(pnl=round(pnl, 6), pnl_pct=round(pnl / spent * 100.0, 4), days=number - bought)

    def finish(self, last: Mapping[str, float], number: int) -> list[dict]:
        """거래 목록. 아직 들고 있는 것을 맨 앞에, 나머지는 최근에 판 것부터."""
        for symbol, row in self.open.items():
            row["last_price"] = last[symbol]
            self._result(row, row["qty"] * last[symbol] - self._bought[symbol][1], number)
        return [*self.open.values(), *reversed(self.closed)]


# ---------------------------------------------------------------- 계산
def run_method_test(cfg: AccountConfig, cash: float, data: TestData,
                    progress: Callable[[float], None] | None = None) -> dict:
    """설정 cfg 와 시작 금액 cash 로 data 의 기간을 돌린 결과. 결과의 모양은 파일 맨 아래 _report 를 봅니다."""
    daily_mode = uses_daily(cfg)
    if [item.symbol for item in data.symbols] != [item.symbol for item in cfg.symbols]:
        raise ValueError("계좌의 종목 목록과 시세의 종목이 다릅니다")
    for item in data.symbols:
        check_bars(item.daily, "symbols", f"{item.symbol} 일봉")
        if not daily_mode:
            check_bars(item.bars, "symbols", f"{item.symbol} 분봉")
    watched = index_symbol(cfg)
    if watched is not None and (data.index is None or data.index.symbol != watched):
        fail("filters.market_trend", f"시장 방향을 볼 {watched} 의 일봉이 없습니다.")
    if data.index is not None:
        check_bars(data.index.daily, "filters.market_trend", f"{data.index.symbol} 일봉")
    if not data.days:
        fail("start", "그 기간의 시세가 없습니다.")

    ready = engine.needed_bars(cfg)
    seconds = None if daily_mode else BAR_SECONDS[cfg.bar]
    feeds = [_Feed(item, data.start, data.end, ready, seconds) for item in data.symbols]
    index = _prepared(data.index.daily, data.start, data.end, ready[1]) if watched is not None else None
    index_cache: dict = {}

    state = AccountState(cash)
    book, hold, skips = _Book(cfg, cash, data.days[0].open_ts), _Hold(cfg, cash), _Skips()
    last: dict[str, float] = {}                                     # 종목 → 마지막으로 본 가격
    equity, held = cash, cash
    fine = [(data.days[0].open_ts, cash, cash)]                     # 판단 봉마다 (시각, 내 돈, 그냥 보유)
    coarse = list(fine)                                             # 거래일마다
    halted = 0
    # 일봉으로 돌 때 첫날의 '전 거래일': 어느 종목이든 가장 최근에 봉이 있던 날
    first_number = day_number(data.days[0].date)
    previous = max((int(feed.daily.day[i - 1]) for feed in feeds
                    if (i := int(np.searchsorted(feed.daily.day, first_number)))), default=None)

    for n, day in enumerate(data.days):
        number = day_number(day.date)
        for feed in feeds:
            feed.begin(day, number)
        index_view = None if index is None else SymbolCtx(index, int(np.searchsorted(index.day, number)) - 1, day,
                                                          index_cache)
        times = [day.open_ts] if daily_mode else sorted({day.open_ts}.union(*(feed.times(day) for feed in feeds)))
        opens: dict[str, float] = {}
        for step, now in enumerate(times):
            view = MarketView(now, day, {feed.symbol: feed.view(now, day, previous) for feed in feeds}, index_view)
            state = engine.begin_day(state, view)
            decision = engine.decide(cfg, view, state)
            skips.see(decision, step == 0 and not daily_mode)
            state = engine.accept(state, decision)

            bars = {}
            for feed in feeds:
                bar = feed.bar(now)
                if bar is not None:
                    bars[feed.symbol] = bar
                    opens.setdefault(feed.symbol, bar.o)
                    last[feed.symbol] = bar.c
                    hold.see(feed.symbol, bar)
            state, done = fills.step_account(state, bars, day, opens, cfg.cost)
            for fill in done:
                book.add(fill, day, n)
            equity = state.cash + sum(pos.qty * last[symbol] for symbol, pos in state.positions.items())
            held = hold.value(last)
            fine.append((day.close_ts if daily_mode else min(now + seconds, day.close_ts), equity, held))
            if progress is not None:
                progress((n + (step + 1) / len(times)) / len(data.days))
        state = fills.drop_day_orders(state)
        closing = [(feed.symbol, bar) for feed in feeds for bar in feed.closing(day)]
        for symbol, bar in closing:
            last[symbol] = bar.c
            hold.see(symbol, bar)
        if closing:
            equity = state.cash + sum(pos.qty * last[symbol] for symbol, pos in state.positions.items())
            held = hold.value(last)
            fine.append((day.close_ts, equity, held))
        halted += state.day_halted
        skips.end_day(day.date)
        coarse.append((day.close_ts, equity, held))
        previous = number

    _match_ledger(state, book)
    return _report(cfg, cash, data, feeds, index, state, book, skips, last, fine, coarse, halted)


def _match_ledger(state: AccountState, book: _Book) -> None:
    """장부를 처음부터 다시 계산한 값이 계산에 쓴 값과 같아야 결과를 냅니다."""
    again = ledger.replay(book.events)
    same = abs(again.cash - state.cash) <= 0.01 and (
        {s: p.qty for s, p in again.positions.items()} == {s: p.qty for s, p in state.positions.items()})
    if not same:
        raise RuntimeError("장부를 다시 계산한 값이 결과와 다릅니다")


# ---------------------------------------------------------------- 결과
def _thin(points: list[tuple]) -> list[dict]:
    """최대 600점. 처음과 끝, 최고점과 최저점은 꼭 남깁니다."""
    keep = range(len(points))
    if len(points) > CURVE_POINTS:
        must = {0, len(points) - 1}
        for col in (1, 2):
            values = [p[col] for p in points]
            must |= {values.index(max(values)), values.index(min(values))}
        room = CURVE_POINTS - len(must)
        gap = (len(points) - 1) / (room - 1)
        keep = sorted(must | {round(i * gap) for i in range(room)})
    return [{"t": points[i][0], "equity": round(points[i][1], 4), "hold": round(points[i][2], 4)} for i in keep]


def _pct(value: float, base: float) -> float:
    return round((value / base - 1.0) * 100.0, 4) if base > 0 else 0.0


def _signed(pct: float) -> str:
    return f"{'−' if pct < 0 else '+'}{abs(pct):.1f}%"


def headline(market: str, cash: float, final: float, return_pct: float, hold_pct: float, traded: bool) -> str:
    """맨 위의 한 문장. 덜 벌었으면 덜 벌었다고 똑같이 분명하게 적습니다."""
    mine, other = round(return_pct, 1) + 0.0, round(hold_pct, 1) + 0.0
    if not traded:
        return f"한 번도 사지 않아 {money(market, cash)} 그대로입니다. 그냥 나눠 사 두었다면 {_signed(other)}입니다."
    text = (f"처음 돈 {money(market, cash)}, 마지막 금액 {money(market, final)}입니다({_signed(mine)}). "
            f"그냥 나눠 사 두었다면 {_signed(other)}")
    gap = round(mine - other, 1)
    if gap == 0:
        return f"{text}로 거의 같습니다."
    if mine < 0 and other < 0:
        word = "덜 잃었습니다" if gap > 0 else "더 잃었습니다"
    elif gap > 0:
        word = "더 벌었습니다"
    else:
        word = "뒤졌습니다" if mine < 0 else "덜 벌었습니다"
    return f"{text}라서 {abs(gap):.1f}%포인트 {word}."


def _tally(row: dict, name: str) -> dict:
    return {"name": name, **row, "few_trades": row["closes"] < FEW_TRADES}


def _halves(days: tuple[MarketDay, ...], coarse: list[tuple]) -> dict | None:
    """기간의 앞 절반과 뒤 절반. coarse[k] 는 k 번째 거래일이 끝난 값(0 = 시작)입니다."""
    if len(days) < 2:
        return None
    middle = len(days) // 2

    def part(first: int, stop: int) -> dict:
        return {"from": days[first].date, "to": days[stop - 1].date, "return_pct": _pct(coarse[stop][1], coarse[first][1]),
                "hold_pct": _pct(coarse[stop][2], coarse[first][2])}

    return {"first": part(0, middle), "second": part(middle, len(days))}


def _notes(cfg: AccountConfig, data: TestData, feeds: list[_Feed], index: Bars | None, skips: _Skips, closes: int,
           holding: int, halted: int) -> list[str]:
    first, end = data.days[0], data.days[-1]
    notes = []
    if closes < FEW_TRADES:
        notes.append(f"판 횟수가 {closes}번으로 적어(기준 {FEW_TRADES}번) 결과가 우연일 수 있습니다.")
    if feeds[0].seconds is None:
        notes.append("일봉으로 계산했습니다. 하루 안에서 가격이 오르내린 순서를 알 수 없어, 손절과 목표에 함께 닿은 날은 "
                     "손절한 것으로 보는 등 불리한 쪽으로 계산했습니다. 실제 결과와 다를 수 있습니다.")
    else:
        notes.append("판단 봉 하나 안에서 가격이 오르내린 순서를 알 수 없을 때는 불리한 쪽으로 계산했습니다. "
                     "가상 계좌는 1분봉으로 체결을 보므로 같은 날도 거래가 조금 다를 수 있습니다.")

    if day_number(first.date) - day_number(data.start) > 7:
        notes.append(f"시세가 {first.date}부터 있어 그날부터 시험했습니다.")
    if day_number(data.end) - day_number(end.date) > 7:
        notes.append(f"시세가 {end.date}까지 있어 그날까지 시험했습니다.")
    for feed in feeds:
        if feed.first_day is None:
            notes.append(f"{feed.symbol}: 시험 기간의 시세가 없어 한 번도 사지 않았습니다. '그냥 보유'에서도 사지 않고 현금으로 두었습니다.")
            continue
        if feed.first_day > day_number(first.date):
            notes.append(f"{feed.symbol}: 시세가 {day_text(feed.first_day)}에 시작합니다. '그냥 보유'도 그날 산 것으로 계산했습니다.")
        if feed.last_day < day_number(end.date):
            notes.append(f"{feed.symbol}: 시세가 {day_text(feed.last_day)}에 끝납니다. 그 뒤로는 마지막 가격 그대로 두고 계산했습니다. "
                         "거래가 정지되거나 상장폐지된 종목이라면 실제 손실은 더 클 수 있습니다.")
    if index is not None and len(index.day) and day_number(end.date) - int(index.day[-1]) > 7:
        notes.append(f"{data.index.symbol} 시세가 {day_text(index.day[-1])}에 끝나, 그 뒤의 시장 방향은 그때 값으로 보았습니다.")
    notes += skips.notes()

    if feeds[0].seconds is not None and any(day.source == "rule" for day in data.days):
        notes.append("장 운영 시간을 확인하지 못한 날은 평소 시간으로 계산했습니다. 일찍 끝난 날에는 마감 전 정리가 다음 거래일로 "
                     "밀렸을 수 있습니다.")
    if halted:
        notes.append(f"하루 손실 한도에 닿아 쉰 날이 {halted}일 있습니다."
                     + (" 실거래는 이때 직접 다시 켤 때까지 멈추지만, 여기서는 다음 거래일에 다시 시작했습니다."
                        if cfg.kind == "real" else ""))
    if holding:
        notes.append(f"끝까지 들고 있는 종목 {holding}개는 마지막 가격으로 계산했습니다. 팔 때 드는 비용은 아직 빼지 않았습니다.")
    notes += data.notes
    notes.append("주문한 수량이 한 번에 모두 체결된 것으로 계산했습니다. 거래가 적은 종목은 실제로 다 사거나 팔지 못할 수 있습니다.")
    notes.append("배당은 양쪽 모두 넣지 않았습니다. 배당을 주는 종목은 '그냥 보유'가 여기 나온 것보다 더 벌었을 것입니다."
                 + (" 해외주식 양도소득세도 빼지 않았습니다." if cfg.market == "US" else ""))
    notes.append("종목 목록은 지금 고른 것입니다. 지금 잘 된 종목을 골라 과거를 보면 실제보다 좋아 보입니다.")
    notes.append("지금까지 시험한 어떤 기법도 비용을 뺀 뒤 꾸준히 버는 것이 확인되지 않았습니다. 지난 결과가 앞으로도 이어진다는 뜻이 아닙니다.")
    return list(dict.fromkeys(notes))


def _report(cfg: AccountConfig, cash: float, data: TestData, feeds: list[_Feed], index: Bars | None, state: AccountState,
            book: _Book, skips: _Skips, last: Mapping[str, float], fine: list[tuple], coarse: list[tuple],
            halted: int) -> dict:
    final, held = fine[-1][1], fine[-1][2]
    return_pct, hold_pct = _pct(final, cash), _pct(held, cash)
    stats = ledger.stats(book.events, last)
    total = stats["total"]
    trades = book.finish(last, len(data.days) - 1)
    cost = cfg.cost
    in_stock = sum(pos.qty * last[symbol] for symbol, pos in state.positions.items())
    sell_cost = 1.0 - (1.0 - cost.slippage_side_pct / 100.0) * (1.0 - (cost.fee_sell_pct + cost.tax_sell_pct) / 100.0)
    names = {item.symbol: item.name for item in cfg.symbols}
    return {
        "kind": "method",
        "headline": headline(cfg.market, cash, final, return_pct, hold_pct, bool(trades)),
        "summary": {
            "start_cash": cash, "final": round(final, 6), "profit": round(final - cash, 6), "return_pct": return_pct,
            "final_if_sold": round(final - in_stock * sell_cost, 6),
            "hold_final": round(held, 6), "hold_return_pct": hold_pct, "diff_pct": round(return_pct - hold_pct, 4),
            "max_drawdown_pct": round(max_drawdown_pct([p[1] for p in fine]), 4),
            "hold_max_drawdown_pct": round(max_drawdown_pct([p[2] for p in fine]), 4),
            "closes": total["closes"], "wins": total["wins"], "win_rate_pct": total["win_rate_pct"],
            "few_trades": total["closes"] < FEW_TRADES, "open_positions": len(state.positions),
            "fees": total["cost"], "slippage": round(book.slippage, 6),
        },
        "halves": _halves(data.days, coarse),
        "curve": _thin(fine if len(data.days) <= FINE_CURVE_DAYS else coarse),
        "by_method": {key: _tally(row, METHODS[key].spec.name) for key, row in stats["by_method"].items()},
        "by_symbol": {key: _tally(row, names[key]) for key, row in stats["by_symbol"].items()},
        "trades": trades[:TRADE_ROWS], "trades_total": len(trades),
        "skipped": sorted(skips.rows.values(), key=lambda row: -row["count"]),
        "days_halted": halted,
        "data": {
            "market": cfg.market, "bar": "1d" if feeds[0].seconds is None else cfg.bar, "start": data.start, "end": data.end,
            "first_day": data.days[0].date, "last_day": data.days[-1].date, "days": len(data.days),
            "bars": sum(count_bars(cfg, data).values()),
            "sources": {feed.symbol: feed.bars.source for feed in feeds},
        },
        "notes": _notes(cfg, data, feeds, index, skips, total["closes"], len(state.positions), halted),
    }
