"""정기 매수 (설계 10.1장). 정한 날마다 같은 금액을 사고, 처음에 한꺼번에 산 경우와 비교합니다.

규칙
- 매일: 그 종목의 거래일마다 삽니다. 매주·매달: 정한 날이 휴장이면 그 종목의 다음 거래일. 31일이 없는 달은 말일.
  마지막 날 뒤로 밀리거나 시세가 14일 넘게 없는 회차는 건너뛰고 notes 에 적습니다.
- 그날 종가(미끄러짐 없음)에 삽니다. 정수 주만 살 때 남은 돈은 그 종목 몫으로 다음 회차에 넘깁니다.
- 배당은 배당락일 전부터 가진 수량에 줍니다. 그 종목의 통화 현금으로 두고, 재투자면 그날 종가에 삽니다.
- 원화 기준이면 '원화 ÷ (그날 환율 × (1+환전 비용))' 만큼 달러로 삽니다.
"""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

from core.trading.config_schema import COST_SPECS, SYMBOL_RE
from core.trading.lab.metrics import (DIVIDEND_TAX_PCT, TRADE_LIMIT, XIRR_MIN_DAYS, Checker, check_bars,
                                      check_dividends, compare_text, day_text, fail, max_drawdown_pct, thin, xirr)
from core.trading.models import money

MAX_YEARS = 30
MAX_BUYS = 8_000
MAX_ITEMS = 10
MAX_AMOUNT = 1_000_000_000_000
LATE_LIMIT_DAYS = 14


@dataclass(frozen=True)
class DcaPlan:
    items: tuple[tuple[str, str, float], ...]   # (시장, 종목, 비율%)
    start: str
    end: str
    currency: str                   # "KRW" | "USD". 국내 종목이 있으면 KRW 만
    amount: float                   # 한 번에 넣는 돈(currency 기준)
    schedule: str                   # "daily" | "weekly" | "monthly"
    weekday: int | None = None      # 0(월)~4(금)
    monthday: int | None = None     # 1~31
    fractional: bool = True
    reinvest_dividends: bool = False
    fee_buy_pct: float | None = 0.0         # None = 그 종목 시장의 기본 수수료
    fee_sell_pct: float | None = 0.0        # None = 그 종목 시장의 기본 수수료 + 세금
    fx_fee_pct: float = 0.0
    dividend_tax_pct: dict | None = None        # {"US": 15, "KR": 15.4}. 없으면 기본값


def check_plan(plan: DcaPlan) -> None:
    check = Checker()
    check.period(plan.start, plan.end, MAX_YEARS)
    currency_ok = check.choice(plan.currency, "currency", "기준 통화", ("KRW", "USD"))
    check.number(plan.amount, "amount", "한 번에 넣을 돈", 0, MAX_AMOUNT, low_open=True)
    if check.choice(plan.schedule, "schedule", "사는 주기", ("daily", "weekly", "monthly")):
        if plan.schedule == "weekly" and (type(plan.weekday) is not int or not 0 <= plan.weekday <= 4):
            check.add("weekday", "요일: 월요일(0)부터 금요일(4) 중에서 골라 주세요.")
        if plan.schedule == "monthly" and (type(plan.monthday) is not int or not 1 <= plan.monthday <= 31):
            check.add("monthday", "날짜: 매달 1일~31일 중에서 골라 주세요.")
    check.flag(plan.fractional, "fractional", "소수점 매수")
    check.flag(plan.reinvest_dividends, "reinvest_dividends", "배당 다시 사기")
    if plan.fee_buy_pct is not None:
        check.number(plan.fee_buy_pct, "fee_buy_pct", "살 때 수수료", 0, 2)
    if plan.fee_sell_pct is not None:
        check.number(plan.fee_sell_pct, "fee_sell_pct", "팔 때 수수료", 0, 2)
    check.number(plan.fx_fee_pct, "fx_fee_pct", "환전 비용", 0, 5)
    tax = plan.dividend_tax_pct
    if tax is not None:
        if not isinstance(tax, dict) or set(tax) - set(DIVIDEND_TAX_PCT):
            check.add("dividend_tax_pct", "배당 세율: 시장(US, KR)마다 숫자로 적어 주세요.")
        else:
            for market, value in tax.items():
                check.number(value, f"dividend_tax_pct.{market}", "배당 세율", 0, 50)

    if not isinstance(plan.items, (tuple, list)) or not 1 <= len(plan.items) <= MAX_ITEMS:
        check.add("items", f"종목: 1~{MAX_ITEMS}개를 골라 주세요.")
        check.done()
    seen, total, weights_ok = set(), 0.0, True
    for n, item in enumerate(plan.items):
        if not isinstance(item, (tuple, list)) or len(item) != 3:
            check.add(f"items.{n}", f"{n + 1}번째 종목: 시장, 종목, 비율을 모두 적어 주세요.")
            weights_ok = False
            continue
        market, symbol, weight = item
        if market not in ("US", "KR"):
            check.add(f"items.{n}.market", f"{n + 1}번째 종목: 시장은 US 또는 KR 입니다.")
        elif not isinstance(symbol, str) or not SYMBOL_RE[market].fullmatch(symbol):
            check.add(f"items.{n}.symbol", f"{n + 1}번째 종목: 종목 코드의 형식이 올바르지 않습니다.")
        elif symbol in seen:
            check.add(f"items.{n}.symbol", f"{n + 1}번째 종목: 같은 종목({symbol})이 두 번 들어 있습니다.")
        else:
            seen.add(symbol)
            if market == "KR" and currency_ok and plan.currency != "KRW":
                check.add("currency", "국내 종목이 있으면 기준 통화는 원화(KRW)여야 합니다.")
        if check.number(weight, f"items.{n}.weight", f"{n + 1}번째 종목 비율", 0, 100, low_open=True):
            total += weight
        else:
            weights_ok = False
    if weights_ok and abs(total - 100.0) > 1e-6:
        check.add("items", f"종목 비율의 합이 100이어야 합니다. 지금은 {total:g}입니다.")
    check.done()


def _fees(plan: DcaPlan, market: str) -> tuple[float, float]:
    """(살 때, 팔 때) 비용의 비율."""
    base = {spec.key: spec.default_for(market) for spec in COST_SPECS}
    buy = base["fee_buy_pct"] if plan.fee_buy_pct is None else plan.fee_buy_pct
    sell = base["fee_sell_pct"] + base["tax_sell_pct"] if plan.fee_sell_pct is None else plan.fee_sell_pct
    return buy / 100.0, sell / 100.0


def _scheduled(plan: DcaPlan) -> list[date]:
    """매주·매달의 정해진 날짜(휴장을 따지기 전)."""
    start, end = date.fromisoformat(plan.start), date.fromisoformat(plan.end)
    out = []
    if plan.schedule == "weekly":
        day = start + timedelta(days=(plan.weekday - start.weekday()) % 7)
        while day <= end:
            out.append(day)
            day += timedelta(days=7)
        return out
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        day = date(year, month, min(plan.monthday, monthrange(year, month)[1]))
        if start <= day <= end:
            out.append(day)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def _buy_days(plan: DcaPlan, symbol: str, days: list[str], notes: list[str]) -> list[str]:
    """이 종목을 실제로 사는 날(회차마다 하나)."""
    if plan.schedule == "daily":
        return list(days)
    out, late, after = [], 0, []
    for wanted in _scheduled(plan):
        i = bisect_left(days, wanted.isoformat())
        if i >= len(days):
            after.append(wanted.isoformat())
        elif (date.fromisoformat(days[i]) - wanted).days > LATE_LIMIT_DAYS:
            late += 1
        else:
            out.append(days[i])
    if after:
        notes.append(f"{symbol}: {after[0]} 회차는 마지막 날까지 살 수 있는 날이 없어 {len(after)}번을 건너뛰었습니다.")
    if late:
        notes.append(f"{symbol}: 시세가 없는 기간의 회차 {late}번은 건너뛰었습니다.")
    return out


class _Item:
    """한 종목의 시세. 날짜별 종가와 환율."""

    def __init__(self, market: str, symbol: str, weight: float, days: list[str], closes: list[float],
                 rates: dict[str, float], dividends: list[tuple[str, float]], tax_pct: float):
        self.market, self.symbol, self.weight = market, symbol, weight
        self.days, self.closes, self.rates = days, closes, rates
        self.tax_pct = tax_pct
        # 배당락일이 시세에 없으면 다음 거래일에 받은 것으로 봅니다
        self.dividends: dict[str, float] = {}
        for day, amount in dividends:
            i = bisect_left(days, day)
            if days[0] <= day and i < len(days):
                self.dividends[days[i]] = self.dividends.get(days[i], 0.0) + amount


def _rates(plan: DcaPlan, market: str, days: list[str], fx: dict, fx_days: list[str],
           borrowed: list[str]) -> dict[str, float]:
    """날짜마다 '이 종목의 가격 → 기준 통화' 에 곱할 값."""
    if plan.currency == "USD" or market == "KR":
        return dict.fromkeys(days, 1.0)
    out = {}
    for day in days:
        i = bisect_right(fx_days, day) - 1
        if i < 0:
            borrowed.append(day)
            i = 0
        out[day] = float(fx[fx_days[i]])
    return out


def _simulate(plan: DcaPlan, item: _Item, contributions: dict[str, float], record: bool) -> dict:
    """한 종목에 날짜별로 contributions(기준 통화)를 넣었을 때."""
    fee = _fees(plan, item.market)[0]
    fx_fee = plan.fx_fee_pct / 100.0 if plan.currency == "KRW" and item.market == "US" else 0.0
    qty = carry = native = native_cost = fees = dividends = price_part = 0.0
    value, buys, skipped = [], [], 0

    def take(money_in: float, price: float, rate: float) -> tuple[float, float]:
        """(산 수량, 쓴 돈). 쓴 돈은 money_in 과 같은 통화."""
        unit = price * (1.0 + fee) * rate
        count = money_in / unit if plan.fractional else math.floor(money_in / unit + 1e-9)
        return count, money_in if plan.fractional else count * unit

    for i, day in enumerate(item.days):
        price, rate = item.closes[i], item.rates[day]
        per_share = item.dividends.get(day)
        if per_share and qty > 0:
            got = qty * per_share * (1.0 - item.tax_pct / 100.0)
            native += got
            dividends += got * rate
            if plan.reinvest_dividends:
                count, spent = take(native, price, 1.0)
                if count > 0:
                    native = 0.0 if plan.fractional else native - spent
                    qty += count
                    native_cost += count * price
                    fees += count * price * fee * rate
                    price_part -= count * price * rate
                    if record:
                        buys.append({"date": day, "symbol": item.symbol, "price": price, "qty": count,
                                     "amount": spent * rate, "fx": rate, "kind": "dividend"})
        money_in = contributions.get(day)
        if money_in:
            carry += money_in
            count, spent = take(carry, price * (1.0 + fx_fee), rate)
            if count > 0:
                carry = 0.0 if plan.fractional else max(carry - spent, 0.0)
                qty += count
                native_cost += count * price
                fees += count * price * rate * ((1.0 + fx_fee) * (1.0 + fee) - 1.0)
                price_part -= count * price * rate
                if record:
                    buys.append({"date": day, "symbol": item.symbol, "price": price, "qty": count,
                                 "amount": spent, "fx": rate, "kind": "buy"})
            else:
                skipped += 1
        value.append(qty * price * rate + carry + native * rate)

    # 주가 몫 = Σ 수량 × (끝 가격 − 산 가격) × 산 날 환율
    last_price = item.closes[-1]
    bought_at_end = 0.0
    if record:
        bought_at_end = sum(b["qty"] * last_price * b["fx"] for b in buys)
    end_rate = item.rates[item.days[-1]]
    return {"qty": qty, "value": value, "fees": fees, "dividends": dividends, "buys": buys, "skipped": skipped,
            "avg_price": native_cost / qty if qty > 0 else None, "price_part": bought_at_end + price_part,
            "sell_value": qty * last_price * end_rate}


def _merge(items: list[_Item], results: list[dict], calendar: list[str]) -> list[float]:
    """종목별 평가액을 하나의 날짜 줄에 맞춰 더합니다. 그 시장이 쉬는 날은 직전 값."""
    total = [0.0] * len(calendar)
    for item, result in zip(items, results):
        i, last = 0, 0.0
        for k, day in enumerate(calendar):
            if i < len(item.days) and item.days[i] == day:
                last = result["value"][i]
                i += 1
            total[k] += last
    return total


def run_dca(plan: DcaPlan, prices: dict, fx: dict, dividends: dict) -> dict:
    """prices: {종목: Bars(일봉)}, fx: {날짜: 1달러의 원화}, dividends: {종목: [(배당락일, 1주 배당)]}."""
    check_plan(plan)
    market = "KR" if plan.currency == "KRW" else "US"
    notes: list[str] = []
    needs_fx = plan.currency == "KRW" and any(m == "US" for m, _, _ in plan.items)
    fx_days = []
    if needs_fx:
        try:
            fx_days = sorted(fx)
            if not fx_days or not all(math.isfinite(fx[d]) and fx[d] > 0 for d in fx_days):
                raise ValueError
        except (TypeError, ValueError):
            fail("fx", "환율 자료가 없거나 올바르지 않아 계산하지 않습니다.")

    items, borrowed, no_dividends = [], [], []
    tax = {**DIVIDEND_TAX_PCT, **(plan.dividend_tax_pct or {})}
    for item_market, symbol, weight in plan.items:
        bars = check_bars(prices.get(symbol), f"prices.{symbol}", symbol)
        days, closes = [], []
        for number, close in zip(bars.day.tolist(), bars.c.tolist()):
            day = day_text(number)
            if not plan.start <= day <= plan.end:
                continue
            if days and days[-1] == day:
                closes[-1] = close
            else:
                days.append(day)
                closes.append(close)
        if not days:
            fail(f"prices.{symbol}", f"{symbol}: 고른 기간에 시세가 없습니다. 기간을 바꿔 주세요.")
        if (date.fromisoformat(days[0]) - date.fromisoformat(plan.start)).days > 7:
            notes.append(f"{symbol}: {days[0]}부터의 시세만 있습니다.")
        found = (dividends or {}).get(symbol)
        if found is None:
            no_dividends.append(symbol)
        rows = check_dividends(found, f"dividends.{symbol}")
        if (date.fromisoformat(plan.end) - date.fromisoformat(days[-1])).days > 7:
            notes.append(f"{symbol} 시세는 {days[-1]}까지만 있어 그날 값으로 계산했습니다.")
        items.append(_Item(item_market, symbol, weight, days, closes,
                           _rates(plan, item_market, days, fx, fx_days, borrowed), rows, tax[item_market]))

    # 상한 확인은 계산 전에
    counts = [len(item.days) if plan.schedule == "daily" else len(_scheduled(plan)) for item in items]
    if sum(counts) > MAX_BUYS:
        span = (date.fromisoformat(plan.end) - date.fromisoformat(plan.start)).days
        fit = int(span * MAX_BUYS / sum(counts))
        fail("start", f"사는 횟수가 {sum(counts):,}번이라 상한 {MAX_BUYS:,}번을 넘습니다. "
                      f"기간을 약 {fit:,}일 이하로 줄이거나 매주·매달로 바꿔 주세요.")

    plans = []
    for item in items:
        share = plan.amount * item.weight / 100.0
        plans.append({day: share for day in _buy_days(plan, item.symbol, item.days, notes)})
    if not any(plans):
        fail("start", "고른 기간에 사는 날이 한 번도 없습니다. 기간을 늘려 주세요.")

    results = [_simulate(plan, item, contributions, True) for item, contributions in zip(items, plans)]
    totals = [sum(c.values()) for c in plans]
    lumps = [_simulate(plan, item, {item.days[0]: total} if total else {}, False)
             for item, total in zip(items, totals)]

    first = min(min(c) for c in plans if c)
    calendar = sorted({day for item in items for day in item.days})
    flows: dict[str, float] = {}
    for contributions in plans:
        for day, amount in contributions.items():
            flows[day] = flows.get(day, 0.0) + amount
    invested_line, running = [], 0.0
    for day in calendar:
        running += flows.get(day, 0.0)
        invested_line.append(running)
    value_line = _merge(items, results, calendar)
    lump_line = _merge(items, lumps, calendar)
    lump_flows: dict[str, float] = {}
    for item, total in zip(items, totals):
        if total:
            lump_flows[item.days[0]] = lump_flows.get(item.days[0], 0.0) + total
    lump_day = min(lump_flows)
    # 한꺼번에 산 쪽은 첫 정기 매수보다 먼저 삽니다. 곡선과 최대 하락도 그날부터 봅니다
    start_at, lump_at = calendar.index(first), calendar.index(lump_day)

    invested = sum(totals)
    value, lump_value = value_line[-1], lump_line[-1]
    profit = value - invested
    total_fees = sum(r["fees"] for r in results)
    total_dividends = sum(r["dividends"] for r in results)
    price_part = sum(r["price_part"] for r in results)
    end = calendar[-1]
    days_long = (date.fromisoformat(end) - date.fromisoformat(first)).days

    rate = None
    if days_long < XIRR_MIN_DAYS:
        notes.append(f"기간이 {XIRR_MIN_DAYS}일보다 짧아 1년으로 바꾼 수익률은 보여 주지 않습니다.")
    else:
        rate = xirr([(day, -flows[day]) for day in sorted(flows)] + [(end, value)])
        if rate is None:
            notes.append("1년으로 바꾼 수익률이 너무 커서 보여 주지 않습니다.")
    if borrowed:
        notes.append(f"{min(borrowed)} 무렵의 환율 자료가 없어 그 뒤의 첫 환율을 썼습니다.")
    if no_dividends:
        notes.append(f"{', '.join(no_dividends)}: 배당 자료를 받지 못해 배당은 0으로 계산했습니다.")
    if needs_fx and not plan.fx_fee_pct:
        notes.append("환전할 때 드는 비용은 0으로 계산했습니다. 실제로는 조금 듭니다.")
    skipped = sum(r["skipped"] for r in results)
    if skipped:
        notes.append(f"돈이 1주 값보다 적어 사지 못하고 다음 회차로 넘긴 것이 {skipped}번 있습니다.")

    buys = sorted((b for r in results for b in r["buys"]), key=lambda b: (b["date"], b["symbol"]))
    if len(buys) > TRADE_LIMIT:
        notes.append(f"산 기록 {len(buys):,}건 가운데 최근 {TRADE_LIMIT:,}건만 보여 줍니다.")

    item_rows = []
    for item, result, total in zip(items, results, totals):
        worth = result["value"][-1]
        item_rows.append({"symbol": item.symbol, "market": item.market, "weight": item.weight, "qty": result["qty"],
                          "avg_price": result["avg_price"], "last_price": item.closes[-1], "invested": total,
                          "value": worth, "profit": worth - total,
                          "return_pct": (worth / total - 1.0) * 100.0 if total else 0.0,
                          "dividends": result["dividends"], "fees": result["fees"]})

    sell_total = 0.0
    for item, result in zip(items, results):
        sell_cost = _fees(plan, item.market)[1]
        fx_fee = plan.fx_fee_pct / 100.0 if plan.currency == "KRW" and item.market == "US" else 0.0
        sell_total += result["sell_value"] * (sell_cost + fx_fee * (1.0 - sell_cost))

    pct = profit / invested * 100.0
    headline = (f"넣은 돈 {money(market, invested)}, 마지막 날({end}) 평가액 {money(market, value)}입니다"
                f"({'+' if pct >= 0 else '−'}{abs(pct):.2f}%). "
                f"처음에 한꺼번에 샀다면 {money(market, lump_value)}입니다. "
                f"{compare_text(market, '나눠 산 쪽이', value, lump_value, invested)} "
                "(한꺼번에 사려면 처음부터 그 돈이 다 있어야 합니다.)")

    return {
        "kind": "dca", "headline": headline, "notes": notes, "currency": plan.currency,
        "start": first, "end": end,
        "invested": invested, "value": value, "profit": profit, "return_pct": pct, "value_if_sold": value - sell_total,
        "xirr_pct": rate,
        "max_drawdown_pct": max_drawdown_pct(value_line[start_at:], [flows.get(d, 0.0) for d in calendar[start_at:]]),
        "dividends": total_dividends, "fees": total_fees,
        "price_profit": price_part, "fx_profit": profit - price_part - total_dividends + total_fees,
        "items": item_rows, "buys": buys[-TRADE_LIMIT:], "buys_truncated": len(buys) > TRADE_LIMIT,
        "curve": thin([{"d": calendar[k], "invested": invested_line[k], "value": value_line[k],
                        "lump_sum": lump_line[k]} for k in range(lump_at, len(calendar))]),
        "lump_sum": {"value": lump_value, "profit": lump_value - invested,
                     "return_pct": (lump_value / invested - 1.0) * 100.0,
                     "max_drawdown_pct": max_drawdown_pct(lump_line[lump_at:], [lump_flows.get(d, 0.0) for d in calendar[lump_at:]]),
                     "note": f"{lump_day}에 모두 샀다고 본 값입니다. 처음부터 그 돈이 다 있었어야 가능합니다."},
    }
