"""
매매 판단 엔진(core/trading) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다. 설계 13장 E-1~E-9.

  E-1  뒤의 봉을 잘라도 판단이 같다 (등록된 모든 기법·거르개를 자동으로 돌림) + 일부러 앞날을 보는 기법을 잡아내는지
  E-2  같은 입력이면 같은 출력, 입력은 바뀌지 않음
  E-3  판단 순서 1~10 과 마감 정리(15분봉, 국내 단일가, 미국 반일장), 하루 손실 기준
  E-4  자리 배정 순서와 이유      E-5  재주문 문턱·시간      E-6  주문 상한이 손절을 막지 않음
  E-7  기법을 꺼도 매도는 계속    E-8  목록에서 뺀 보유 종목 관리    E-9  import 규칙
  지표가 옛 코드(pandas)와 같은 값인지, 사용자 문장에 쓰지 않기로 한 말이 없는지도 봅니다.

다른 test_trading_*.py 가 이 파일의 도구(check, walk, make_cfg, simulate …)를 함께 씁니다.
실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_engine.py
"""
import ast
import hashlib
import json
import os
import socket
import subprocess
import sys
import traceback
from dataclasses import replace
from datetime import datetime, timedelta, timezone

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
REAL_DATA_DIR = os.path.join(PROJECT_ROOT, "data")

# ---------------------------------------------------------------------------
# 0. 안전장치: 운영 data/ 해시, 네트워크 차단
# ---------------------------------------------------------------------------


def _hash_tree(path):
    out = {}
    for root, _dirs, files in os.walk(path):
        for name in sorted(files):
            full = os.path.join(root, name)
            with open(full, "rb") as f:
                out[os.path.relpath(full, path)] = hashlib.sha256(f.read()).hexdigest()
    return out


DATA_BEFORE = _hash_tree(REAL_DATA_DIR)
NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import numpy as np  # noqa: E402

from core.trading import engine, fills  # noqa: E402
from core.trading.config_schema import default_config, validate_config  # noqa: E402
from core.trading.filters import FILTERS  # noqa: E402
from core.trading.guards import GUARDS  # noqa: E402
from core.trading.indicators import SymbolCtx  # noqa: E402
from core.trading.methods.base import default_params, no_entry  # noqa: E402
from core.trading.methods.registry import METHODS, holds_overnight  # noqa: E402
from core.trading.models import (BAR_SECONDS, REASON_CODES, AccountState, Bar, Bars, Check, Cost, EntryResult,  # noqa: E402
                                 EntrySignal, ExitResult, LastExit, MarketDay, MarketView, PendingOrder, Position, RunFlags,
                                 SymbolView, day_number, round_price, state_from_dict, state_to_dict)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not cond else ""))


def raises(error, work):
    try:
        work()
    except error:
        return True
    return False


def finish(tests):
    """시험을 차례로 돌리고 안전장치를 확인한 뒤 종료 코드를 돌려줍니다."""
    for test in tests:
        print(f"\n{(test.__doc__ or test.__name__).strip()}")
        try:
            test()
        except Exception:
            traceback.print_exc()
            check(f"{test.__name__} 실행", False, "예외")
    print("\n안전장치")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, str(NET_ATTEMPTS))
    check("운영 data/ 그대로", _hash_tree(REAL_DATA_DIR) == DATA_BEFORE)
    failed = [name for name, ok in RESULTS if not ok]
    print(f"\n결과: {len(RESULTS) - len(failed)}/{len(RESULTS)} 통과" + (f", 실패: {failed}" if failed else ""))
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# 도구: 거래일, 지어낸 봉, 설정, 모의 진행
# ---------------------------------------------------------------------------
def market_day(date, market="US", half=False):
    """US 겨울 시간(14:30~21:00 UTC, 반일장 18:00), KR(00:00~06:30 UTC, 연속 거래는 06:20 까지)."""
    midnight = int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp())
    if market == "KR":
        return MarketDay("KR", date, midnight, midnight + 23_400, midnight + 22_800)
    close = midnight + (18 if half else 21) * 3600
    return MarketDay("US", date, midnight + 52_200, close, close)


def trading_dates(count, start="2026-01-05"):
    out, day = [], datetime.fromisoformat(start)
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return out


def bars_of(rows, source="synthetic"):
    """[(t, o, h, l, c, v, day)] → Bars"""
    cols = list(zip(*rows)) if rows else [[]] * 7
    return Bars(np.array(cols[0], dtype=np.int64), *(np.array(col, dtype=float) for col in cols[1:6]),
                np.array(cols[6], dtype=np.int32), source)


def head(bars, n):
    """앞의 n 개만 남긴 봉(뒤가 정말로 없는 자료)."""
    return Bars(*(getattr(bars, k)[:n].copy() for k in ("t", "o", "h", "l", "c", "v", "day")), bars.source)


def walk(seed, days, bar="5m", price=100.0, vol=0.002):
    """제멋대로 움직이는 봉. 밤사이 갭과 장중 급락·급등을 섞습니다."""
    rng = np.random.default_rng(seed)
    sec, rows = BAR_SECONDS[bar], []
    for d in days:
        price *= 1 + rng.normal(0, 0.012) * (rng.random() < 0.8)        # 갭
        for t in range(d.open_ts, d.close_ts, sec):
            move = rng.normal(0, vol) + (rng.choice([-0.03, 0.02]) if rng.random() < 0.01 else 0)
            o = price * (1 + rng.normal(0, vol / 4))
            c = price * (1 + move)
            h = max(o, c) * (1 + abs(rng.normal(0, vol / 2)))
            l = min(o, c) * (1 - abs(rng.normal(0, vol / 2)))
            v = float(round(rng.lognormal(8, 0.8)))
            o, h, l, c = (round(x, 2) for x in (o, h, l, c))
            if t >= d.trade_end_ts:         # 국내 단일가 시간에는 거래가 없음
                o = h = l = c = round(price, 2)
                v = 0.0
            rows.append((t, o, h, l, c, v, day_number(d.date)))
            price = c
    return bars_of(rows)


def flat_bars(d, closes, bar="5m", volume=1000.0, spread=0.0):
    """하루치 봉. 종가 목록을 주면 시가 = 직전 종가."""
    rows, prev = [], closes[0]
    for n, c in enumerate(closes):
        rows.append((d.open_ts + n * BAR_SECONDS[bar], prev, max(prev, c) + spread, min(prev, c) - spread, c, volume,
                     day_number(d.date)))
        prev = c
    return bars_of(rows)


def daily_bars(before, count=30, price=100.0, volume=1_000_000.0, seed=None):
    """before(거래일) 전까지의 일봉 count 개."""
    rng = np.random.default_rng(seed) if seed is not None else None
    rows, day = [], datetime.fromisoformat(before)
    while len(rows) < count:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            rows.append(day.strftime("%Y-%m-%d"))
    out = []
    for date in reversed(rows):
        o = price
        if rng is not None:
            price = round(price * (1 + rng.normal(0, 0.02)), 2)
        out.append((market_day(date).open_ts, o, max(o, price) * 1.01, min(o, price) * 0.99, price, volume,
                    day_number(date)))
    return bars_of(out)


def make_raw(market="US", kind="paper", symbols=("AAA",), on=("vwap_reversion",), **changes):
    """검사를 통과하는 설정. changes 는 "limits.max_positions" 처럼 점으로 이은 칸 이름을 __ 로 적습니다."""
    raw = default_config(kind, market)
    raw.update(id="real" if kind == "real" else "p_00000001", name="연습", created_at=1_766_570_000,
               symbols=[{"symbol": s, "name": "예시"} for s in symbols])
    if kind == "real":
        raw["real_limits"].update(budget_total=10_000, max_order_amount=5_000)
    for method in on:
        raw["methods"][method]["on"] = True
    for path, value in changes.items():
        *parents, last = path.split("__")
        target = raw
        for part in parents:
            target = target[part]
        target[last] = value
    return raw


def make_cfg(**kwargs):
    cfg, errors = validate_config(make_raw(**kwargs))
    assert not errors, errors
    return cfg


# 며칠치 봉에서도 여러 번 사고팔도록 폭을 좁힌 값
LIVELY = {"methods__vwap_reversion__params__n_pct": 0.3, "methods__vwap_reversion__params__m_pct": 0.3,
          "methods__swing_repeat__params__up_pct": 0.5, "methods__swing_repeat__params__down_pct": 0.5}
NO_FILTERS = {"filters__liquidity__on": False, "filters__session_edges__on": False}


def view_at(d, now, prices, daily=True, **ctxs):
    """종목마다 {종목: 종가 목록 또는 Bars 또는 None}. 마감된 봉은 now 앞의 것까지."""
    symbols = {}
    for symbol, data in prices.items():
        bars = data if isinstance(data, Bars) else flat_bars(d, data)
        past = ctxs.get("daily_bars") or daily_bars(d.date)
        i = int(np.searchsorted(bars.t, now)) - 1
        symbols[symbol] = SymbolView(SymbolCtx(bars, i, d), SymbolCtx(past, len(past.t) - 1, d) if daily else None,
                                     float(bars.c[i]) if i >= 0 else None)
    return MarketView(now, d, symbols)


def position(symbol="AAA", method="vwap_reversion", entry=100.0, qty=10, day="2026-01-05", **more):
    values = dict(symbol=symbol, qty=qty, entry_price=entry, entry_ts=market_day(day).open_ts, entry_day=day,
                  method_id=method, method_stop=None, high_since_entry=entry, last_price=entry)
    values.update(more)
    return Position(**values)


def pending(symbol="AAA", side="BUY", kind="limit", price=99.0, qty=10, placed=0, method="vwap_reversion", **more):
    values = dict(local_id=f"o_{placed}_{symbol}_{side[0]}", symbol=symbol, side=side, kind=kind, price=price,
                  trigger_base="price", trigger=0.0, qty=qty, filled=0.0, placed_ts=placed, method_id=method,
                  reason_code="ENTRY" if side == "BUY" else "METHOD_EXIT", reason="걸어 둔 주문",
                  budget=(price or 100.0) * qty * 1.002)
    values.update(more)
    return PendingOrder(**values)


def state_of(day="2026-01-05", cash=10_000.0, positions=(), orders=(), **more):
    held = {p.symbol: p for p in positions}
    base = cash + sum(p.qty * p.entry_price for p in positions)
    return AccountState(cash, held, {o.local_id: o for o in orders}, day=day, **{"day_start_equity": base, **more})


def simulate(cfg, data, days, cash=100_000.0, start=1, daily=None, tweak=None, reload=False, watch=None, method_cost=None,
             index=None):
    """봉마다 decide → accept → step_account. 모든 종목의 봉 시각이 같다고 봅니다. (상태, [(거래일, 체결)]) 반환.
    index 는 시장 방향 거르개가 볼 시장 일봉입니다."""
    by_number = {day_number(d.date): d for d in days}
    any_bars = next(iter(data.values()))
    lists = {s: [getattr(b, k).tolist() for k in ("t", "o", "h", "l", "c", "v")] for s, b in data.items()}
    caches = {s: {} for s in data}
    state, done, opens = AccountState(cash), [], {}
    for i in range(start, len(any_bars.t)):
        d = by_number[int(any_bars.day[i])]
        now = int(any_bars.t[i])
        if any_bars.day[i] != any_bars.day[i - 1] or not opens:
            opens = {s: cols[1][i] for s, cols in lists.items()}
        view = MarketView(now, d, {
            s: SymbolView(SymbolCtx(b, i - 1, d, caches[s]), daily, lists[s][4][i - 1]) for s, b in data.items()}, index)
        state = engine.begin_day(state, view)
        decision = engine.decide(cfg, view, state)
        if watch:
            watch(view, state, decision)
        state = engine.accept(state, decision)
        if tweak:
            tweak(state)
        bars = {s: Bar(*(col[i] for col in cols)) for s, cols in lists.items()}
        state, new = fills.step_account(state, bars, d, opens, method_cost or cfg.cost)
        done += [(d.date, fill) for fill in new]
        if reload:
            state = state_from_dict(json.loads(json.dumps(state_to_dict(state))))
    return state, done


def simulate_daily(cfg, data, days, first, index, cash=100_000.0, watch=None):
    """하루 한 번 장 시작에 판단하고 그날 일봉 하나로 체결합니다. 모든 종목의 날짜가 days 와 같다고 봅니다."""
    caches, index_cache = {s: {} for s in data}, {}
    state, done = AccountState(cash), []
    for i in range(first, len(days)):
        d = days[i]
        view = MarketView(d.open_ts, d, {
            s: SymbolView(None, SymbolCtx(b, i - 1, d, caches[s]), float(b.c[i - 1])) for s, b in data.items()},
            SymbolCtx(index, i - 1, d, index_cache))
        state = engine.begin_day(state, view)
        decision = engine.decide(cfg, view, state)
        if watch:
            watch(view, state, decision)
        state = engine.accept(state, decision)
        bars = {s: Bar(d.open_ts, *(float(getattr(b, k)[i]) for k in "ohlcv")) for s, b in data.items()}
        state, new = fills.step_account(state, bars, d, {s: bar.o for s, bar in bars.items()}, cfg.cost)
        done += [(d.date, fill) for fill in new]
    return state, done


DAY = market_day("2026-01-05")
FALLING = [100.0, 100.0, 100.0, 99.5, 99.4]         # VWAP 보다 낮게 끝남 → 살 조건
RISING = [100.0, 100.0, 100.0, 100.5, 100.6]        # VWAP 보다 높게 끝남


def after(d, bars, bar="5m"):
    return d.open_ts + bars * BAR_SECONDS[bar]


def row(decision, symbol="AAA"):
    return next(r for r in decision.symbols if r.symbol == symbol)


def ops(decision):
    return [(i.op, i.symbol, i.side, i.kind) for i in decision.intents]


# ---------------------------------------------------------------------------
# E-1
# ---------------------------------------------------------------------------
def variants(specs, market="US"):
    """기본값, 최솟값, 최댓값(기간은 자료 길이에 맞게), 켜고 끄는 값을 뒤집은 것."""
    base = default_params(specs, market)
    out = [base, {**base, **{s.key: not base[s.key] for s in specs if s.kind == "bool"}}]
    out.append({**base, **{s.key: s.min for s in specs if s.kind in ("int", "float")}})
    return out


def method_answers(method, p, bars, i, d, now, cache=None):
    x = SymbolCtx(bars, i, d, cache)
    last = LastExit(method.spec.id, 100.0, d.open_ts - 86_400, "2026-01-02", 2, "METHOD_EXIT")
    pos = position(method=method.spec.id, entry=99.0, high_since_entry=101.0, bars_held=3, days_held=1)
    return (method.entry(x, p, d, now, None), method.entry(x, p, d, now, last),
            method.exit(x, p, pos, Cost(0.1, 0.1, 0.0, 0.025, 0.02)))


def looks_ahead(method, bars, days):
    """뒤를 자른 자료와 판단이 다른 자리 수, 살펴본 자리 수, 사려고 한 자리 수."""
    different = seen = signals = 0
    by_number = {day_number(d.date): d for d in days}
    for p in variants(method.spec.params):
        cache = {}
        for i in range(0, len(bars.t) - 1, 5):
            d = by_number[int(bars.day[i + 1])]
            now = int(bars.t[i + 1])
            full = method_answers(method, p, bars, i, d, now, cache)
            cut = method_answers(method, p, head(bars, i + 1), i, d, now)
            different += full != cut
            signals += full[0].signal is not None
            seen += 1
    return different, seen, signals


class _Cheater:
    """일부러 다음 봉을 훔쳐보는 기법. E-1 이 잡아내는지 보려고 시험에서만 씁니다."""
    spec = METHODS["vwap_reversion"].spec

    def entry(self, x, p, day, now, last):
        ahead = x._bars.c[min(x._i + 1, len(x._bars.c) - 1)]
        return EntryResult((), EntrySignal("limit", float(ahead)), "")

    def exit(self, x, p, pos, cost):
        return METHODS["vwap_reversion"].exit(x, p, pos, cost)


def test_no_lookahead():
    """E-1 뒤의 봉을 잘라도 같은 판단"""
    days = [market_day(d) for d in trading_dates(6)]
    intraday = walk(7, days)
    long_days = [market_day(d) for d in trading_dates(420, "2024-05-06")]
    rng_daily = bars_of([(d.open_ts, *vals, day_number(d.date)) for d, vals in zip(long_days, _daily_walk(420))])
    for method in METHODS.values():
        daily = method.spec.timeframe == "daily"
        different, seen, signals = looks_ahead(method, rng_daily if daily else intraday, long_days if daily else days)
        check(f"{method.spec.name}: {seen}자리에서 모두 같음", different == 0, f"{different}자리 다름")
        check(f"{method.spec.name}: 살 조건이 된 자리가 있어 시험이 헛돌지 않음", signals > 0)
    different, _, _ = looks_ahead(_Cheater(), intraday, days)
    check("앞날을 보는 기법은 잡아냄", different > 0)

    for item in FILTERS.values():
        different = 0
        for method in METHODS.values():
            for p in variants(item.spec.params):
                for i in range(0, len(intraday.t) - 1, 29):
                    d = next(d for d in days if day_number(d.date) == int(intraday.day[i + 1]))
                    now = int(intraday.t[i + 1])
                    j = 380 + i % 30
                    full = item.check(SymbolCtx(intraday, i, d), SymbolCtx(rng_daily, j, d), SymbolCtx(rng_daily, j, d),
                                      method.spec, p, d, now)
                    cut_daily = SymbolCtx(head(rng_daily, j + 1), j, d)
                    cut = item.check(SymbolCtx(head(intraday, i + 1), i, d), cut_daily, cut_daily, method.spec, p, d, now)
                    different += full != cut
        check(f"거르개 {item.spec.name}: 모두 같음", different == 0, f"{different}자리 다름")

    x = SymbolCtx(intraday, 100, days[1])
    for name, call in {"c": lambda: x.c(-1), "vwap": lambda: x.vwap(-1), "sma": lambda: x.sma(5, back=-1),
                       "highest": lambda: x.highest(5, back=-1), "macd": lambda: x.macd(12, 26, 9, back=-1)}.items():
        check(f"back 이 음수면 오류: {name}", raises(ValueError, call))
    check("i 가 범위를 넘으면 오류", raises(ValueError, lambda: SymbolCtx(intraday, len(intraday.t), days[0])))
    shared = {}
    SymbolCtx(intraday, 0, days[0], shared)
    check("다른 봉과 cache 를 섞으면 오류", raises(ValueError, lambda: SymbolCtx(rng_daily, 0, days[0], shared)))


def _daily_walk(count, seed=3):
    rng, price, out = np.random.default_rng(seed), 100.0, []
    for _ in range(count):
        o = price * (1 + rng.normal(0, 0.005))
        c = price * (1 + rng.normal(0.0003, 0.02))
        out.append((o, max(o, c) * 1.005, min(o, c) * 0.995, c, float(rng.integers(1e6, 5e6))))
        price = c
    return out


def all_filters(raw):
    """거르개를 모두 켭니다. 사고파는 일이 생기도록 ADX·RSI 는 기준을 가장 넓게 둡니다."""
    for item in raw["filters"].values():
        item["on"] = True
    raw["filters"]["adx"]["params"].update(reversal_max=100, trend_min=0)
    raw["filters"]["rsi"]["params"].update(reversal_max=100, trend_max=100)
    return raw


def _label(on):
    return METHODS[on[0]].spec.name if len(on) == 1 else "모두 켬"


def test_whole_decision_no_lookahead():
    """E-1 판단 전체(모든 기법·거르개를 켠 계좌)도 뒤를 잘라 같음"""
    days = [market_day(d) for d in trading_dates(5)]
    bars = walk(21, days)
    past = daily_bars("2026-01-05", 300, seed=5)
    x_daily = SymbolCtx(past, len(past.t) - 1, days[0])
    rising = daily_bars("2026-01-05", 60)
    index = SymbolCtx(replace(rising, c=rising.c + np.arange(60.0)), 59, days[0])
    for on in [*((key,) for key in METHODS), tuple(METHODS)]:
        cfg, errors = validate_config(all_filters(make_raw(on=on, **LIVELY)))
        different = []

        def watch(view, state, decision):
            i = int(np.searchsorted(bars.t, view.now)) - 1
            x = SymbolCtx(head(bars, i + 1), i, view.day)
            cut = replace(view, symbols={"AAA": replace(view.symbols["AAA"], ctx=x)})
            if engine.decide(cfg, cut, state) != decision:
                different.append(view.now)

        _, done = simulate(cfg, {"AAA": bars}, days, daily=x_daily, watch=watch, index=index)
        traded = done or METHODS[on[0]].spec.timeframe == "daily"      # 일봉 기법은 아래 시험에서 거래까지 봅니다
        check(f"{_label(on)}: 모든 판단이 같음(체결 {len(done)}건)", not errors and not different and traded,
              f"{errors} {len(different)}번 다름")


def test_daily_decision_no_lookahead():
    """E-1 일봉으로 하루 한 번 판단하는 계좌도 뒤를 잘라 같음"""
    days = [market_day(d) for d in trading_dates(520, "2024-01-02")]
    numbers = [day_number(d.date) for d in days]

    def series(seed):
        return bars_of([(d.open_ts, *row, n) for d, row, n in zip(days, _daily_walk(520, seed), numbers)])

    data, index = {"AAA": series(3), "BBB": series(4)}, series(8)
    dailies = tuple(key for key, method in METHODS.items() if method.spec.timeframe == "daily")
    for on in [*((key,) for key in dailies), dailies]:
        raw = all_filters(make_raw(symbols=("AAA", "BBB"), on=on))
        raw["filters"]["market_trend"]["params"]["n"] = 10
        cfg, errors = validate_config(raw)
        different = []

        def watch(view, state, decision):
            i = numbers.index(day_number(view.day.date))

            def cut(bars):
                return SymbolCtx(head(bars, i), i - 1, view.day)

            short = replace(view, symbols={s: replace(seen, daily=cut(data[s])) for s, seen in view.symbols.items()},
                            index_daily=cut(index))
            if engine.decide(cfg, short, state) != decision:
                different.append(view.day.date)

        _, done = simulate_daily(cfg, data, days, 1, index, watch=watch)
        sides = {fill.side for _, fill in done}
        check(f"{_label(on)}: 모든 판단이 같음(체결 {len(done)}건)", not errors and not different and sides == {"BUY", "SELL"},
              f"{errors} {len(different)}번 다름, {sides}")


# ---------------------------------------------------------------------------
# 지표
# ---------------------------------------------------------------------------
def test_indicators():
    """지표: 옛 코드(pandas)와 같은 값, 오늘 누적 지표의 경계"""
    import pandas as pd
    from core.vwap.strategy import VwapStrategy
    days = [market_day(d) for d in trading_dates(4)]
    bars = walk(11, days)
    df = pd.DataFrame({"open": bars.o, "high": bars.h, "low": bars.l, "close": bars.c, "volume": bars.v})
    close = df["close"]
    x = SymbolCtx(bars, len(bars.t) - 1, days[-1])

    def same(name, mine, theirs, first):
        pairs = [(mine(back), float(theirs.iloc[-1 - back])) for back in range(len(df) - first)]
        worst = max(abs(a - b) for a, b in pairs)
        check(f"{name} 값이 pandas 와 같음", worst < 1e-6, f"가장 큰 차이 {worst}")
        check(f"{name} 은 자료가 모자라면 None", mine(len(df) - first) is None and mine(len(df)) is None)

    same("평균", lambda b: x.sma(20, b), close.rolling(20).mean(), 19)
    same("표준편차", lambda b: x.std(20, b), close.rolling(20).std(ddof=0), 19)
    same("EMA", lambda b: x.ema(20, b), close.ewm(alpha=2 / 21, adjust=False).mean(), 59)
    same("RSI", lambda b: x.rsi(14, b), VwapStrategy.calculate_rsi(df), 69)
    same("ADX", lambda b: x.adx(14, b), VwapStrategy.calculate_adx(df), 69)
    same("최고가", lambda b: x.highest(10, b), df["high"].rolling(10).max(), 9)
    same("최저가", lambda b: x.lowest(10, b), df["low"].rolling(10).min(), 9)
    same("평균 거래량", lambda b: x.avg_volume(10, b), df["volume"].rolling(10).mean(), 9)
    same("평균 거래대금", lambda b: x.avg_value(10, b), (close * df["volume"]).rolling(10).mean(), 9)
    line = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    same("MACD", lambda b: (x.macd(12, 26, 9, b) or (None,))[0], line, 104)
    same("MACD 평균선", lambda b: (x.macd(12, 26, 9, b) or (None, None))[1], line.ewm(span=9, adjust=False).mean(), 104)
    check("최고가의 기본은 지금 봉을 뺌", x.highest(1) == float(bars.h[-2]))

    still = SymbolCtx(flat_bars(DAY, [50.0] * 78), 77, DAY)
    check("전혀 움직이지 않으면 RSI 50, ADX 0", still.rsi(14) == 50.0 and still.adx(14) == 0.0)
    up = SymbolCtx(flat_bars(DAY, [50.0 + n for n in range(78)]), 77, DAY)
    check("내린 적이 없으면 RSI 100", up.rsi(14) == 100.0)

    first_of_day2 = int(np.searchsorted(bars.t, days[1].open_ts))
    opened = SymbolCtx(bars, first_of_day2 - 1, days[1])
    check("장이 막 열려 오늘 봉이 없으면 오늘 누적 지표가 비어 있음",
          (opened.vwap(), opened.vwap_sd(), opened.session_bars(), opened.session_range(5, days[1].open_ts + 900))
          == (None, None, 0, None))
    one = SymbolCtx(bars, first_of_day2, days[1])
    check("오늘 첫 봉이 마감되면 그 봉의 값", abs(one.vwap() - float(bars.c[first_of_day2])) < 1e-9
          and one.session_bars() == 1)
    check("back 으로 어제로 넘어가면 None", one.vwap(1) is None)

    rows = flat_bars(DAY, [100, 101, 102, 99, 98, 97], spread=0.5)
    x6 = SymbolCtx(rows, 5, DAY)
    v = [1000.0] * 6
    c = [100, 101, 102, 99, 98, 97]
    vwap = sum(a * b for a, b in zip(c, v)) / sum(v)
    running = [sum(c[:n + 1]) / (n + 1) for n in range(6)]
    sd = (sum((a - m) ** 2 for a, m in zip(c, running)) / 6) ** 0.5
    check("VWAP 과 표준편차를 손으로 계산한 값", abs(x6.vwap() - vwap) < 1e-9 and abs(x6.vwap_sd() - sd) < 1e-9)
    check("처음 15분 범위", x6.session_range(15, after(DAY, 6)) == (102.5, 99.5), str(x6.session_range(15, after(DAY, 6))))
    check("그 시간이 다 지나기 전에는 범위가 없음", x6.session_range(15, after(DAY, 2)) is None)
    late = SymbolCtx(Bars(*(getattr(rows, k)[2:] for k in ("t", "o", "h", "l", "c", "v", "day")), "synthetic"), 3, DAY)
    check("장 시작 봉이 빠져 있으면 VWAP 을 내지 않음", late.vwap() is None and late.session_bars() == 0)
    silent = SymbolCtx(flat_bars(DAY, [100.0, 100.0], volume=0.0), 1, DAY)
    check("거래가 한 번도 없으면 VWAP 이 없음", silent.vwap() is None)
    empty = SymbolCtx(bars_of([]), -1, DAY)
    check("봉이 하나도 없어도 오류 없이 None", empty.c() is None and empty.vwap() is None and empty.sma(5) is None
          and empty.rsi(14) is None and empty.macd(12, 26, 9) is None)
    past = daily_bars("2026-01-09", 10)
    check("일봉으로 지난 거래일 세기", SymbolCtx(past, 9, market_day("2026-01-09")).days_since("2026-01-07") == 2)


# ---------------------------------------------------------------------------
# E-2
# ---------------------------------------------------------------------------
def test_pure():
    """E-2 같은 입력 같은 출력, 입력은 그대로"""
    days = [market_day(d) for d in trading_dates(8)]
    data = {"AAA": walk(1, days), "BBB": walk(2, days), "CCC": walk(3, days)}
    cfg = make_cfg(symbols=("AAA", "BBB", "CCC"), on=("vwap_reversion",), limits__max_positions=2,
                   **LIVELY, **NO_FILTERS)
    bad = []

    def watch(view, state, decision):
        before, cfg_before = state_to_dict(state), cfg.to_dict()
        again = engine.decide(cfg, view, state)
        accepted = engine.accept(state, decision)
        engine.begin_day(state, replace(view, day=market_day("2026-03-02")))
        middle = state_to_dict(accepted)
        bars = {s: Bar(view.now, 100, 101, 50, 100, 10) for s in data}
        fills.step_account(accepted, bars, view.day, {}, cfg.cost)
        fills.drop_day_orders(accepted)
        if again != decision or state_to_dict(state) != before or cfg.to_dict() != cfg_before \
                or state_to_dict(accepted) != middle:
            bad.append(view.now)

    first, done = simulate(cfg, data, days, watch=watch)
    check("decide·accept·begin_day·step_account 가 입력을 바꾸지 않음", not bad, f"{len(bad)}번")
    second, again = simulate(cfg, data, days)
    check("처음부터 다시 돌려도 같은 체결과 상태", done == again and first == second and len(done) > 5, str(len(done)))
    third, reloaded = simulate(cfg, data, days, reload=True)
    check("봉마다 저장했다 다시 읽어도 같은 체결과 상태", reloaded == done and third == first)
    check("모양이 다른 상태 파일은 거부", all(raises(ValueError, lambda bad=bad: state_from_dict(bad)) for bad in (
        {}, {**state_to_dict(first), "x": 1}, {**state_to_dict(first), "positions": [1]}, None)))


# ---------------------------------------------------------------------------
# E-3
# ---------------------------------------------------------------------------
def test_order_of_rules():
    """E-3 판단 순서"""
    cfg = make_cfg(**NO_FILTERS)
    now = after(DAY, 5)
    view = view_at(DAY, now, {"AAA": FALLING})
    decision = engine.decide(cfg, view, state_of())
    vwap = SymbolCtx(flat_bars(DAY, FALLING), 4, DAY).vwap()
    want = round(vwap * 0.99, 2)
    intent = decision.intents[0]
    check("살 조건이면 VWAP 보다 1% 낮은 지정가", (intent.op, intent.kind, intent.price) == ("place", "limit", want), str(intent))
    unit = want * 1.00025 * 1.001
    check("수량 = 평가액의 20% 안에서 살 수 있는 정수 주", intent.qty == int(2000 / unit) and intent.budget <= 2000)
    check("이유에 VWAP 과 지정가가 들어 있음", "VWAP" in intent.reason and f"${want:.2f}" in intent.reason, intent.reason)

    for label, moment in (("장 시작 전", DAY.open_ts - 60), ("장 마감", DAY.trade_end_ts)):
        closed = engine.decide(cfg, replace(view, now=moment), state_of(positions=[position()]))
        check(f"1. {label}에는 의도 없음", closed.account_code == "MARKET_CLOSED" and not closed.intents)
    kr = market_day("2026-01-05", "KR")
    kr_cfg = make_cfg(market="KR", symbols=("005930",), **NO_FILTERS)
    closed = engine.decide(kr_cfg, MarketView(kr.trade_end_ts, kr, {}), state_of())
    check("1. 국내는 종가 단일가(15:20)부터 닫힌 것으로 봄", closed.account_code == "MARKET_CLOSED")
    check("거래일 기준을 잡지 않고 부르면 오류", raises(ValueError, lambda: engine.decide(cfg, view, state_of(day="2026-01-02"))))

    # 2. 하루 손실
    held = position(entry=100.0, qty=50)
    orders = [pending("BBB", placed=now - 600), pending("AAA", "SELL", price=110.0, placed=now - 600)]
    losing = state_of(cash=5000, positions=[held], orders=orders, day_start_equity=10_600.0)
    two = make_cfg(symbols=("AAA", "BBB"), **NO_FILTERS)
    view2 = view_at(DAY, now, {"AAA": FALLING, "BBB": FALLING})
    loss = engine.decide(two, view2, losing)
    check("2. 하루 손실 한도: 보유는 시장가, 매수 주문은 취소",
          sorted(ops(loss)) == [("cancel", "BBB", "BUY", "limit"), ("replace", "AAA", "SELL", "market")], str(ops(loss)))
    check("2. 가상은 오늘만 쉼", loss.halt == "day" and loss.account_code == "DAILY_LOSS")
    real = make_cfg(kind="real", symbols=("AAA", "BBB"), **NO_FILTERS)
    check("2. 실거래는 다시 켤 때까지 멈춤", engine.decide(real, view2, losing).halt == "stop")
    halted = engine.accept(losing, loss)
    later = engine.decide(two, view2, replace(halted, positions={}, pending={}, cash=20_000.0))
    check("2. 한 번 멈춘 날에는 평가액이 돌아와도 사지 않음", not later.intents and row(later).reason_code == "DAY_HALTED")
    edge = engine.decide(two, view2, replace(losing, day_start_equity=(5000 + 50 * 99.4) / 0.95))
    check("2. 한도에 정확히 닿으면 멈춤", edge.halt == "day")

    # 3. 보유 종목: 앞의 규칙이 이긴다
    last = after(DAY, 77)
    late_prices = [100.0] * 75 + [90.0, 90.0]
    guards = {"guards__max_hold__on": True, "guards__max_hold__params__days": 1}
    old_buy = position(day="2026-01-05", days_held=3)
    state = state_of(positions=[old_buy])
    late = view_at(DAY, last, {"AAA": late_prices})
    check("3. 마감 정리가 가장 먼저", row(engine.decide(make_cfg(**guards, **NO_FILTERS), late, state)).reason_code == "FLATTEN")
    noon = view_at(DAY, after(DAY, 5), {"AAA": [100, 100, 100, 100, 90]})
    check("3. 그다음 오래 들고 있지 않기",
          row(engine.decide(make_cfg(**guards, **NO_FILTERS), noon, state)).reason_code == "MAX_HOLD")
    stopped = engine.decide(cfg, noon, state)
    check("3. 그다음 손절", row(stopped).reason_code == "STOP_LOSS" and ops(stopped) == [("place", "AAA", "SELL", "market")])
    rising = engine.decide(cfg, view_at(DAY, now, {"AAA": RISING}), state_of(positions=[position()]))
    check("3. 손절이 아니면 기법의 매도 지정가", ops(rising) == [("place", "AAA", "SELL", "limit")]
          and rising.intents[0].reason_code == "METHOD_EXIT" and row(rising).status == "holding")
    waiting = engine.decide(cfg, view, state_of(positions=[position()]))
    check("3. 팔 조건이 아니면 들고 있음", not waiting.intents and row(waiting).reason_code == "HOLD"
          and row(waiting).stop_price == 97.0)
    withdrawn = engine.decide(cfg, view, state_of(positions=[position()], orders=[pending(side="SELL", price=102.0)]))
    check("3. 기법의 팔 조건이 사라지면 매도 주문 취소", ops(withdrawn) == [("cancel", "AAA", "SELL", "limit")])
    both = make_cfg(guards__take_profit__on=True, guards__take_profit__params__pct=0.5, **NO_FILTERS)
    lower = engine.decide(both, view_at(DAY, now, {"AAA": RISING}), state_of(positions=[position()]))
    check("3. 매도 지정가는 기법 목표와 익절 중 낮은 값",
          (lower.intents[0].price, lower.intents[0].reason_code) == (100.5, "TAKE_PROFIT"), str(lower.intents[0]))
    selling = pending(side="SELL", kind="market", price=None, reason_code="FLATTEN", placed=1)
    again = engine.decide(cfg, noon, state_of(positions=[position()], orders=[selling]))
    check("3. 이미 시장가로 파는 중이면 또 내지 않음", ops(again) == [("keep", "AAA", "SELL", "market")])

    # 3. 시세가 없거나 믿을 수 없을 때
    sell = pending(side="SELL", price=102.0)
    blind = replace(view, symbols={"AAA": replace(view.symbols["AAA"], blocked_code="DATA_UNTRUSTED", last_price=None)})
    state = state_of(positions=[position()], orders=[sell])
    unsure = engine.decide(cfg, blind, state)
    check("3. 시세를 못 믿으면 걸린 매도와 손절가를 그대로 둠", ops(unsure) == [("keep", "AAA", "SELL", "limit")]
          and row(unsure).reason_code == "DATA_UNTRUSTED" and row(unsure).stop_price == 97.0)
    cheap = replace(view, symbols={"AAA": replace(view.symbols["AAA"], blocked_code="DATA_UNTRUSTED", last_price=96.0)})
    check("3. 봉을 못 믿어도 현재가가 있으면 손절", row(engine.decide(cfg, cheap, state)).reason_code == "STOP_LOSS")
    gone = engine.decide(cfg, MarketView(last, DAY, {}), state)
    check("3. 시세가 아예 없어도 마감 정리는 함", row(gone).reason_code == "FLATTEN")
    locked = replace(view, symbols={"AAA": replace(view.symbols["AAA"], blocked_code="LOCKED", last_price=50.0)})
    check("3. 잠긴 종목은 건드리지 않음", not engine.decide(cfg, locked, state).intents)

    # 4. 사지 못하는 이유
    def blocked(cfg=cfg, view=view, state=None, flags=RunFlags(), name=""):
        result = engine.decide(cfg, view, state or state_of(), flags)
        return row(result).reason_code, [i.op for i in result.intents], row(result).checks

    for code in ("USER_HOLDING", "WARNING_STOCK", "LOCKED", "DATA_STALE", "DATA_UNTRUSTED", "DATA_SHORT"):
        seen = replace(view, symbols={"AAA": replace(view.symbols["AAA"], blocked_code=code)})
        got, intents, checks = blocked(view=seen)
        check(f"4. {code} 이면 사지 않고 검사 목록은 보여 줌", got == code and not intents and checks)
    check("4. 새로 사기 멈춤", blocked(flags=RunFlags(buy_paused=True))[:2] == ("BUY_PAUSED", []))
    check("4. 설정 오류", blocked(flags=RunFlags(config_error="x"))[:2] == ("CONFIG_INVALID", []))
    check("4. 오늘 손절한 종목", blocked(state=state_of(stopped_today={"AAA"}))[:2] == ("REBUY_BLOCKED", []))
    rebuy = make_cfg(guards__no_rebuy_after_stop__on=False, **NO_FILTERS)
    check("4. 그 지키기를 끄면 다시 삼", blocked(cfg=rebuy, state=state_of(stopped_today={"AAA"}))[0] == "ENTRY")
    check("4. 조건이 아니면 NO_SIGNAL", blocked(view=view_at(DAY, now, {"AAA": RISING}))[0] == "NO_SIGNAL")
    check("4. 장이 막 열려 오늘 봉이 없으면 DATA_SHORT",
          blocked(view=view_at(DAY, DAY.open_ts, {"AAA": FALLING}))[0] == "DATA_SHORT")
    check("4. 시세가 없는 종목은 DATA_SHORT", blocked(view=MarketView(now, DAY, {}))[0] == "DATA_SHORT")
    edges = make_cfg(filters__liquidity__on=False)
    check("4. 장 시작 직후는 거르개가 막음", blocked(cfg=make_cfg(
        filters__liquidity__on=False, filters__session_edges__params__first_min=30))[0] == "FILTERED")
    check("4. 장 끝나기 15분 전부터 막음",
          blocked(cfg=edges, view=view_at(DAY, after(DAY, 75), {"AAA": [100.0] * 74 + [99.0]}))[0] == "FILTERED")
    thin = view_at(DAY, now, {"AAA": FALLING}, daily_bars=daily_bars(DAY.date, volume=100))
    check("4. 거래대금이 적으면 막음", blocked(cfg=make_cfg(), view=thin)[0] == "FILTERED")
    young = view_at(DAY, now, {"AAA": FALLING}, daily_bars=daily_bars(DAY.date, count=19))
    check("4. 일봉이 모자라면 DATA_SHORT", blocked(cfg=make_cfg(), view=young)[0] == "DATA_SHORT")
    no_edges = make_cfg(**NO_FILTERS)
    near = view_at(DAY, after(DAY, 76), {"AAA": [100.0] * 75 + [99.0]})
    check("4. 정리할 시간이 되면 하루 안에 파는 기법은 새로 사지 않음", blocked(cfg=no_edges, view=near)[0] == "FILTERED")
    swing = make_cfg(on=("swing_repeat",), **NO_FILTERS)
    check("4. 밤을 넘기는 기법은 그때도 삼", blocked(cfg=swing, view=near)[0] == "ENTRY")
    orders = [pending(placed=now - 600)]
    for label, flags, moment in (("새로 사기 멈춤", RunFlags(buy_paused=True), view), ("조건이 사라짐", RunFlags(),
                                 view_at(DAY, now, {"AAA": RISING}))):
        result = engine.decide(cfg, moment, state_of(orders=orders), flags)
        check(f"5. {label}: 걸린 매수 주문 취소", ops(result) == [("cancel", "AAA", "BUY", "limit")])

    # 7. 수량
    small = engine.decide(cfg, view, state_of(cash=300.0))
    check("7. 한 종목에 쓸 돈이 1주보다 적으면 BELOW_ONE_SHARE", row(small).reason_code == "BELOW_ONE_SHARE")
    poor = engine.decide(cfg, replace(view, symbols={**view.symbols, "BBB": view.symbols["AAA"]}),
                         state_of(cash=100.0, positions=[position("BBB", "swing_repeat", qty=100)]))
    check("7. 현금이 모자라면 NO_CASH", row(poor).reason_code == "NO_CASH")
    for args, want_qty in ((dict(equity=10_000, free_cash=10_000), 1), (dict(equity=10_000, free_cash=10_000, invested=9_950), 0)):
        qty, _ = engine.size_order(replace(real, real_limits=replace(real.real_limits, max_order_amount=150)),
                                   limit_price=100.0, **args)
        check(f"7. 실거래는 1회 금액과 남은 총액 안에서만 ({args.get('invested', 0):,} 투자 중)", qty == want_qty, str(qty))
    all_in = make_cfg(limits__position_pct=100, limits__cash_reserve_pct=0, **NO_FILTERS)
    whole = engine.decide(all_in, view, state_of(cash=9_876.54)).intents[0]
    check("7. 돈을 다 써도 잡아 둔 돈이 현금을 넘지 않음", whole.budget <= 9_876.54 < whole.budget + want * 1.01)
    codes = {r.reason_code for r in decision.symbols} | {i.reason_code for i in loss.intents}
    check("사유 코드는 정해진 목록 안에 있음", codes <= REASON_CODES)


def test_user_sell():
    """E-3 팔기를 누른 종목, 잠긴 종목이 차지한 돈"""
    cfg = make_cfg(symbols=("AAA", "BBB"), **NO_FILTERS)
    now = after(DAY, 5)
    view = view_at(DAY, now, {"AAA": FALLING, "BBB": FALLING})
    flags = RunFlags(sell_now=frozenset({"AAA"}))
    old = pending(side="SELL", price=102.0, placed=now - 30)
    held = state_of(positions=[position()], orders=[old])
    sold = engine.decide(cfg, view, held, flags)
    check("팔기를 누르면 걸린 지정가를 시장가로 바꿔 팜", ops(sold)[0] == ("replace", "AAA", "SELL", "market")
          and row(sold).reason_code == "USER_SELL", str(ops(sold)))
    check("다른 종목은 하던 대로 삼", row(sold, "BBB").reason_code == "ENTRY")
    tight = make_cfg(symbols=("AAA",), limits__orders_per_hour=1, limits__orders_per_day=1, **NO_FILTERS)
    full = replace(held, order_times=[now - 60])
    check("주문 상한에 걸리지 않음", ops(engine.decide(tight, view, full, flags)) == [("replace", "AAA", "SELL", "market")])
    locked = replace(view, symbols={**view.symbols, "AAA": replace(view.symbols["AAA"], blocked_code="LOCKED")})
    check("잠긴 종목은 팔기를 눌러도 팔지 않음", row(engine.decide(cfg, locked, held, flags)).reason_code == "LOCKED")
    after_sell = state_of(last_exit={"AAA": LastExit("vwap_reversion", 99.0, now - 60, DAY.date, 0, "USER_SELL")})
    off = make_cfg(symbols=("AAA",), guards__no_rebuy_after_stop__on=False, **NO_FILTERS)
    again = engine.decide(off, view, after_sell)
    check("직접 판 날에는 지키기를 꺼도 다시 사지 않음", row(again).reason_code == "REBUY_BLOCKED" and not again.intents)
    check("이유에 직접 팔았다고 적음", "직접 판" in row(again).reason, row(again).reason)
    waiting = engine.decide(off, view, state_of(orders=[pending(placed=now - 600)]), flags)
    check("아직 사지 못한 종목이면 걸린 매수를 취소", ops(waiting) == [("cancel", "AAA", "BUY", "limit")])
    next_day = market_day("2026-01-06")
    fresh = view_at(next_day, after(next_day, 5), {"AAA": flat_bars(next_day, FALLING)})
    tomorrow = engine.decide(off, fresh, replace(after_sell, day="2026-01-06"))
    check("다음 거래일에는 다시 삼", row(tomorrow).reason_code == "ENTRY", str(row(tomorrow)))

    # 나눠 사는 중에 잠긴 종목: 남은 매수 주문의 돈은 다른 종목이 쓰지 못하고, 자리는 한 번만 셉니다
    part = pending(qty=80, price=99.0, placed=now - 600)
    half = state_of(cash=9_000.0, positions=[position(qty=10)], orders=[part])
    room = make_cfg(symbols=("AAA", "BBB"), limits__max_positions=2, limits__position_pct=100,
                    limits__cash_reserve_pct=0, **NO_FILTERS)
    other = engine.decide(room, locked, half)
    bought = [i for i in other.intents if i.symbol == "BBB"]
    check("잠긴 종목의 남은 매수 주문이 쓸 돈을 남겨 둠", len(bought) == 1 and bought[0].budget <= 9_000.0 - part.budget,
          str(other.intents))


def test_flatten_every_market():
    """E-3 마감 정리: 봉 길이·시장·반일장과 상관없이 그날 안에 팔림"""
    cases = [("미국 1분", "US", "1m", False), ("미국 5분", "US", "5m", False), ("미국 15분", "US", "15m", False),
             ("미국 반일장 5분", "US", "5m", True), ("미국 반일장 15분", "US", "15m", True),
             ("국내 1분", "KR", "1m", False), ("국내 5분", "KR", "5m", False), ("국내 15분", "KR", "15m", False)]
    for label, market, bar, half in cases:
        dates = trading_dates(2)
        days = [market_day(dates[0], market, half), market_day(dates[1], market)]
        symbol = "AAA" if market == "US" else "005930"
        # 세 봉 뒤에 0.3% 내려 그대로 머무는 날: 반드시 한 번 사고, 정리 말고는 팔 이유가 없음
        base, rows = 100.0 if market == "US" else 70_000.0, []
        for d in days:
            count = (d.close_ts - d.open_ts) // BAR_SECONDS[bar]
            part = flat_bars(d, [base] * 3 + [base * 0.997] * (count - 3), bar)
            part.v[part.t >= d.trade_end_ts] = 0.0
            rows.append(part)
        bars = Bars(*(np.concatenate([getattr(r, k) for r in rows]) for k in ("t", "o", "h", "l", "c", "v", "day")), "synthetic")
        cfg = make_cfg(market=market, symbols=(symbol,), bar=bar, guards__stop_loss__on=False,
                       methods__vwap_reversion__params__n_pct=0.05, methods__vwap_reversion__params__m_pct=20, **NO_FILTERS)
        _, done = simulate(cfg, {symbol: bars}, days, cash=100_000.0 if market == "US" else 10_000_000.0)
        sells = [(d, f) for d, f in done if f.side == "SELL"]
        first = [f for d, f in sells if d == dates[0]]
        bought = [f for d, f in done if f.side == "BUY" and d == dates[0]]
        ok = len(bought) == 1 and len(first) == 1 and first[-1].reason_code == "FLATTEN" and first[-1].ts < days[0].trade_end_ts
        check(f"{label}: 첫날 산 종목이 첫날 정리됨", ok, f"산 {len(bought)}, 판 {[(f.reason_code, days[0].trade_end_ts - f.ts) for f in first]}")

    cfg = make_cfg(**NO_FILTERS)
    second = market_day("2026-01-06")
    left = state_of(day="2026-01-06", positions=[position(day="2026-01-05")])
    decision = engine.decide(cfg, view_at(second, second.open_ts, {"AAA": flat_bars(DAY, RISING)}), left)
    check("전날 정리하지 못한 종목은 다음 날 첫 판단에서 정리", row(decision).reason_code == "FLATTEN")
    swing = state_of(day="2026-01-06", positions=[position(day="2026-01-05", method="swing_repeat")])
    decision = engine.decide(cfg, view_at(second, second.open_ts, {"AAA": flat_bars(DAY, RISING)}), swing)
    check("밤을 넘기는 기법으로 산 종목은 정리하지 않음", decision.intents[0].reason_code == "METHOD_EXIT")
    everything = make_cfg(guards__flatten__params__scope="all", **NO_FILTERS)
    last = view_at(DAY, after(DAY, 77), {"AAA": [100.0] * 77})
    decision = engine.decide(everything, last, state_of(positions=[position(method="swing_repeat")]))
    check("'모두'를 고르면 그것도 정리", row(decision).reason_code == "FLATTEN")


def test_day_start():
    """E-3 하루 손실의 기준 금액은 거래일이 바뀔 때만 새로 잡힘"""
    first, second = market_day("2026-01-05"), market_day("2026-01-06")
    morning = view_at(first, first.open_ts, {"AAA": FALLING})
    state = engine.begin_day(AccountState(1000.0, {"AAA": position()}), morning)
    check("첫날 기준 = 현금 + 가진 주식", state.day_start_equity == 2000.0 and state.day == "2026-01-05")
    moved = view_at(first, after(first, 5), {"AAA": FALLING})
    check("오늘 산 종목은 들고 있던 날이 0(장부에서 상태를 다시 만든 날)", state.positions["AAA"].days_held == 0)
    check("같은 날 다시 불러도 그대로", engine.begin_day(state, moved) is state)
    reloaded = state_from_dict(json.loads(json.dumps(state_to_dict(state))))
    check("저장했다 다시 읽어도 그대로", engine.begin_day(reloaded, moved).day_start_equity == 2000.0 and reloaded == state)

    busy = replace(state, day_halted=True, stopped_today={"BBB"}, entered_today={("AAA", "vwap_reversion")},
                   order_times=[first.open_ts - 10, second.open_ts - 60],
                   last_exit={"BBB": LastExit("swing_repeat", 50.0, 1, "2026-01-05", 0, "METHOD_EXIT")},
                   pending={"a": pending(), "b": pending(side="SELL", kind="market", price=None)})
    next_view = view_at(second, second.open_ts, {"AAA": flat_bars(first, [100.0, 99.4])})
    new = engine.begin_day(busy, next_view)
    check("다음 거래일: 기준을 새로 잡고 하루 기록을 비움", new.day_start_equity == round(1000 + 10 * 99.4, 6)
          and not new.day_halted and not new.stopped_today and not new.entered_today)
    check("다음 거래일: 지정가는 사라지고 시장가 매도만 남음", list(new.pending) == ["b"])
    check("다음 거래일: 들고 있던 날과 판 뒤 지난 날이 하루 늘어남",
          new.positions["AAA"].days_held == 1 and new.last_exit["BBB"].days_ago == 1)
    check("하루가 지난 주문 시각은 지움", new.order_times == [second.open_ts - 60])
    friday = market_day("2026-01-09")
    jump = engine.begin_day(busy, view_at(friday, friday.open_ts, {"AAA": flat_bars(first, [100.0])}))
    check("며칠 꺼져 있었으면 일봉으로 거래일을 셈", jump.positions["AAA"].days_held == 4, str(jump.positions["AAA"].days_held))
    dark = engine.begin_day(busy, MarketView(second.open_ts, second, {}))
    check("시세가 없으면 마지막으로 본 가격으로 평가", dark.day_start_equity == 2000.0)
    check("날짜가 거꾸로 가면 바꾸지 않음", engine.begin_day(new, morning) is new)


# ---------------------------------------------------------------------------
# E-4 ~ E-8
# ---------------------------------------------------------------------------
def test_slots():
    """E-4 자리 배정: 우선순위 → 세기 → 목록 순서"""
    names = ("AAA", "BBB", "CCC", "DDD")
    prices = {"AAA": FALLING, "BBB": [100, 100, 100, 99, 98.5], "CCC": FALLING, "DDD": RISING}
    now = after(DAY, 5)
    cfg = make_cfg(symbols=names, limits__max_positions=1, **NO_FILTERS)
    decision = engine.decide(cfg, view_at(DAY, now, prices), state_of())
    check("세기가 가장 큰 종목 하나만 삼", ops(decision) == [("place", "BBB", "BUY", "limit")], str(ops(decision)))
    check("밀린 종목은 NO_SLOT 과 이유", row(decision).reason_code == "NO_SLOT" and "BBB" in row(decision).reason
          and "뚜렷한" in row(decision).reason, row(decision).reason)
    two = engine.decide(replace(cfg, limits=replace(cfg.limits, max_positions=2)), view_at(DAY, now, prices), state_of())
    check("세기가 같으면 목록 순서", [i.symbol for i in two.intents] == ["BBB", "AAA"] and row(two, "CCC").reason_code == "NO_SLOT")

    ranked = make_cfg(symbols=names, on=("vwap_reversion", "swing_repeat"), limits__max_positions=1,
                      methods__swing_repeat__priority=1, methods__vwap_reversion__priority=2, **NO_FILTERS)
    last_exit = {s: LastExit("vwap_reversion", 1.0, 1, "2026-01-02", 1, "METHOD_EXIT") for s in names}
    first = engine.decide(ranked, view_at(DAY, now, prices), state_of(last_exit=last_exit))
    check("우선순위가 높은 기법이 먼저", first.intents[0].method_id == "swing_repeat" and first.intents[0].symbol == "AAA")
    check("이유에 우선순위를 적지 않음(같은 기법끼리는 목록 순서)", "목록" in row(first, "BBB").reason, row(first, "BBB").reason)

    order = pending("CCC", price=98.7, placed=now - 60)
    held = engine.decide(cfg, view_at(DAY, now, prices), state_of(orders=[order]))
    check("걸린 주문의 자리는 더 센 후보가 나와도 그대로", ops(held) == [("keep", "CCC", "BUY", "limit")]
          and row(held, "BBB").reason_code == "NO_SLOT")
    full = engine.decide(cfg, view_at(DAY, now, prices), state_of(positions=[position("DDD")]))
    check("보유 종목도 자리를 차지", not [i for i in full.intents if i.side == "BUY"])

    cash = make_cfg(symbols=names, limits__max_positions=3, limits__position_pct=60, limits__cash_reserve_pct=0, **NO_FILTERS)
    decision = engine.decide(cash, view_at(DAY, now, prices), state_of(cash=1000.0))
    spent = sum(i.budget for i in decision.intents)
    check("여러 종목을 사도 잡아 둔 돈의 합이 현금 안", 600 < spent <= 1000 and len(decision.intents) == 2, str(spent))
    frozen = view_at(DAY, now, prices)
    frozen = replace(frozen, symbols={**frozen.symbols, "CCC": replace(frozen.symbols["CCC"], blocked_code="LOCKED")})
    decision = engine.decide(cfg, frozen, state_of(orders=[order]))
    check("잠긴 종목의 매수 주문은 건드리지 않지만 자리는 차지", not decision.intents and row(decision, "BBB").reason_code == "NO_SLOT")


def test_reprice():
    """E-5 재주문 문턱과 시간"""
    cfg = make_cfg(**NO_FILTERS)
    now = after(DAY, 5)
    view = view_at(DAY, now, {"AAA": FALLING})
    target = engine.decide(cfg, view, state_of()).intents[0].price

    def result(price, age, side="BUY", view=view):
        order = pending(side=side, price=price, placed=now - age)
        state = state_of(orders=[order], positions=[position()] if side == "SELL" else [])
        return [(i.op, i.price) for i in engine.decide(cfg, view, state).intents]

    check("차이가 0.3% 보다 작으면 그대로", result(round(target * 1.002, 2), 3600) == [("keep", round(target * 1.002, 2))])
    check("차이가 크고 5분이 지났으면 바꿈", result(round(target * 1.01, 2), 300) == [("replace", target)])
    check("5분이 안 지났으면 그대로", result(round(target * 1.01, 2), 299) == [("keep", round(target * 1.01, 2))])
    up = view_at(DAY, now, {"AAA": RISING})
    sell = engine.decide(cfg, up, state_of(positions=[position()])).intents[0].price
    check("매도 주문도 같은 규칙", result(round(sell * 1.01, 2), 300, "SELL", up) == [("replace", sell)]
          and result(round(sell * 1.01, 2), 10, "SELL", up)[0][0] == "keep")
    crash = view_at(DAY, now, {"AAA": [100, 100, 100, 100, 90]})
    check("손절은 방금 주문을 냈어도 기다리지 않음", result(103.0, 0, "SELL", crash) == [("replace", None)])
    order = pending(price=target, qty=1, placed=now - 3600)
    check("수량만 달라진 매수는 그대로", ops(engine.decide(cfg, view, state_of(orders=[order]))) == [("keep", "AAA", "BUY", "limit")])

    def said(price, age, side="BUY", view=view):
        """걸린 주문이 있을 때 화면에 보이는 문장. 걸린 주문의 문장은 '걸어 둔 주문.' 입니다."""
        order = pending(side=side, price=price, placed=now - age, reason="걸어 둔 주문.")
        return row(engine.decide(cfg, view, state_of(orders=[order], positions=[position()] if side == "SELL" else []))).reason

    near_text, new_text = "가격 차이가 작아 이 주문을 그대로 둡니다.", "주문한 지 얼마 안 되어 이 주문을 그대로 둡니다."
    check("그대로 두면 주문을 낼 때의 문장과 까닭(매수)",
          said(round(target * 1.002, 2), 3600) == f"걸어 둔 주문. {near_text}"
          and said(round(target * 1.01, 2), 299) == f"걸어 둔 주문. {new_text}" and said(target, 3600) == "걸어 둔 주문.",
          said(round(target * 1.002, 2), 3600))
    check("그대로 두면 주문을 낼 때의 문장과 까닭(매도)",
          said(round(sell * 1.002, 2), 3600, "SELL", up).startswith(f"보유 중입니다. 걸어 둔 주문. {near_text} 손절가는 ")
          and said(round(sell * 1.01, 2), 10, "SELL", up).startswith(f"보유 중입니다. 걸어 둔 주문. {new_text} 손절가는 "),
          said(round(sell * 1.002, 2), 3600, "SELL", up))
    fresh = row(engine.decide(cfg, up, state_of(positions=[position()])))
    check("새로 내는 매도 문장에는 새 가격", f"지정가 ${sell:.2f}." in fresh.reason and "그대로" not in fresh.reason, fresh.reason)


def test_order_limit():
    """E-6 주문 상한: 새 주문은 막고 손절·정리·취소는 막지 않음"""
    cfg = make_cfg(symbols=("AAA", "BBB"), limits__orders_per_hour=2, **NO_FILTERS)
    now = after(DAY, 5)
    busy = [now - 100, now - 200]
    view = view_at(DAY, now, {"AAA": FALLING, "BBB": [100, 100, 100, 100, 90]})
    decision = engine.decide(cfg, view, state_of(positions=[position("BBB")], order_times=busy))
    check("상한이면 새로 사지 않음", row(decision).reason_code == "ORDER_LIMIT")
    check("그래도 손절은 나감", ops(decision) == [("place", "BBB", "SELL", "market")], str(ops(decision)))
    rising = view_at(DAY, now, {"AAA": RISING, "BBB": RISING})
    cancel = engine.decide(cfg, rising, state_of(orders=[pending()], order_times=busy))
    check("취소도 나감", ops(cancel) == [("cancel", "AAA", "BUY", "limit")])
    flat = engine.decide(cfg, view_at(DAY, after(DAY, 77), {"AAA": [100.0] * 77}),
                         state_of(positions=[position()], order_times=[after(DAY, 77) - 1] * 5))
    check("마감 정리도 나감", ops(flat) == [("place", "AAA", "SELL", "market")])
    blocked = engine.decide(cfg, rising, state_of(positions=[position()], order_times=busy))
    check("지정가 매도는 상한에 걸림(손절은 계속 지킴)", not blocked.intents and row(blocked).stop_price == 97.0
          and row(blocked).reason_code == "ORDER_LIMIT")
    one = engine.decide(cfg, view_at(DAY, now, {"AAA": FALLING, "BBB": FALLING}), state_of(order_times=busy[:1]))
    check("한 판단 안에서도 상한을 셈", len(one.intents) == 1 and row(one, "BBB").reason_code == "ORDER_LIMIT")
    old = engine.decide(cfg, view, state_of(order_times=[now - 3600, now - 3601]))
    check("1시간이 지난 주문은 세지 않음", row(old).reason_code == "ENTRY")
    daily = replace(cfg, limits=replace(cfg.limits, orders_per_hour=60, orders_per_day=2))
    late = after(DAY, 40)
    view = view_at(DAY, late, {"AAA": [100.0] * 39 + [99.0], "BBB": RISING * 8})
    check("하루 상한", row(engine.decide(daily, view, state_of(order_times=[DAY.open_ts, DAY.open_ts + 1]))).reason_code == "ORDER_LIMIT")
    check("어제 주문은 오늘 상한에 넣지 않음", row(engine.decide(daily, view, state_of(order_times=[DAY.open_ts - 9] * 5))).reason_code == "ENTRY")
    counted = engine.accept(state_of(), engine.decide(cfg, view_at(DAY, now, {"AAA": FALLING}), state_of()))
    check("낸 주문의 시각을 기록", counted.order_times == [now])


def test_method_off_and_removed():
    """E-7, E-8 기법을 끄거나 목록에서 빼도 산 종목은 끝까지 관리"""
    now = after(DAY, 5)
    rising = view_at(DAY, now, {"AAA": RISING})
    crash = view_at(DAY, now, {"AAA": [100, 100, 100, 100, 90]})
    held = state_of(positions=[position()])
    normal = engine.decide(make_cfg(**NO_FILTERS), rising, held).intents
    off = make_cfg(on=(), **NO_FILTERS)
    missing = replace(off, methods={})
    removed = make_cfg(symbols=("BBB",), **NO_FILTERS)
    for label, cfg in (("기법을 끔", off), ("설정에 그 기법이 없음", missing), ("목록에서 뺌", removed)):
        check(f"{label}: 기법의 매도 주문은 그대로 나감", engine.decide(cfg, rising, held).intents == normal and normal)
        check(f"{label}: 손절도 나감", row(engine.decide(cfg, crash, held)).reason_code == "STOP_LOSS")
        check(f"{label}: 새로 사지는 않음",
              not engine.decide(cfg, view_at(DAY, now, {"AAA": FALLING}), state_of()).intents)
        cancelled = engine.decide(cfg, view_at(DAY, now, {"AAA": FALLING}), state_of(orders=[pending()]))
        check(f"{label}: 걸려 있던 매수 주문은 취소", ops(cancelled) == [("cancel", "AAA", "BUY", "limit")])
    unknown = state_of(positions=[position(method="사라진_기법")])
    result = engine.decide(off, crash, unknown)
    check("코드에서 없어진 기법으로 산 종목은 넓은 손절로 지킴", row(result).reason_code == "STOP_LOSS"
          and row(result).stop_price == 92.0 and holds_overnight("사라진_기법"))


def test_once_per_day_and_breakout():
    """하루 한 번만 사는 기법, 돌파 매수, 기법의 손절선 (시험용 기법을 잠깐 등록)"""
    base = METHODS["vwap_reversion"].spec

    class Breakout:
        spec = replace(base, id="test_breakout", name="시험용 돌파", once_per_day=True, params=())
        signal = EntrySignal("breakout", None, "session_open", 1.0, cap_pct=1.0, method_stop=98.0)

        def entry(self, x, p, day, now, last):
            return EntryResult((), self.signal, "오늘 시가보다 많이 오르면 삽니다.")

        def exit(self, x, p, pos, cost):
            from core.trading.methods.base import hold
            return hold(Check("x", "x", None, None, "==", False, note="계속 들고 있습니다."))

    METHODS["test_breakout"] = Breakout()
    try:
        cfg = make_cfg(on=("test_breakout",), methods__test_breakout__priority=5, **NO_FILTERS)
        now = after(DAY, 5)
        view = view_at(DAY, now, {"AAA": FALLING})
        decision = engine.decide(cfg, view, state_of())
        intent = decision.intents[0]
        check("돌파 매수 의도", (intent.kind, intent.trigger_base, intent.trigger, intent.price, intent.cap_pct, intent.method_stop)
              == ("breakout", "session_open", 1.0, None, 1.0, 98.0), str(intent))
        again = engine.decide(cfg, view, state_of(entered_today={("AAA", "test_breakout")}))
        check("하루 한 번", row(again).reason_code == "ONCE_PER_DAY" and not again.intents)
        state = engine.accept(state_of(), decision)
        state, done = fills.step_account(state, {"AAA": Bar(now, 99.4, 101.5, 99.3, 101.2, 100)}, DAY, {"AAA": 100.0}, Cost())
        check("오늘 시가 100 + 1 에서 사고 기법 손절선이 손절가가 됨",
              done[0].price == 101.0 and (state.positions["AAA"].stop_price, state.positions["AAA"].stop_code) == (98.0, "METHOD_STOP"))
        check("산 기록이 남음", state.entered_today == {("AAA", "test_breakout")})
        next_view = view_at(DAY, after(DAY, 6), {"AAA": FALLING + [101.2]})
        held = engine.accept(state, engine.decide(cfg, next_view, state))
        check("다음 판단에서도 기법 손절선 유지", held.positions["AAA"].stop_code == "METHOD_STOP")
        keep = engine.accept(state_of(), decision)
        later = view_at(DAY, after(DAY, 7), {"AAA": FALLING + [99.4, 99.4]})
        check("기준가가 그대로인 돌파 주문은 바꾸지 않음", ops(engine.decide(cfg, later, keep)) == [("keep", "AAA", "BUY", "breakout")])
        kr_day = market_day("2026-01-05", "KR")
        kr = make_cfg(market="KR", symbols=("005930",), on=("test_breakout",), methods__test_breakout__priority=5, **NO_FILTERS)
        kr_view = view_at(kr_day, after(kr_day, 5), {"005930": [70_000.0] * 5})
        for bad in (EntrySignal("limit", float("nan")), EntrySignal("breakout", None, "price", float("inf"), 1.0)):
            Breakout.signal = bad
            check(f"기법이 숫자가 아닌 가격을 내면 사지 않음({bad.kind})", not engine.decide(cfg, view, state_of()).intents
                  and not engine.decide(kr, kr_view, state_of()).intents)
        Breakout.exit = lambda self, x, p, pos, cost: ExitResult((), "limit", float("nan"), "")
        held = state_of(positions=[position("005930", "test_breakout", 70_000.0)])
        check("팔 가격이 숫자가 아니면 손절만 지킴", not engine.decide(kr, kr_view, held).intents)
    finally:
        del METHODS["test_breakout"]


def test_trailing_and_swing():
    """따라가는 손절, 사팔사팔의 다시 사기"""
    now = after(DAY, 5)
    cfg = make_cfg(guards__trailing__on=True, **NO_FILTERS)
    view = view_at(DAY, now, {"AAA": RISING})
    low = row(engine.decide(cfg, view, state_of(positions=[position(high_since_entry=101.9)])))
    high = row(engine.decide(cfg, view, state_of(positions=[position(high_since_entry=102.0)])))
    check("2% 오르기 전에는 보통 손절", (low.stop_price, low.stop_code) == (97.0, "STOP_LOSS"))
    check("2% 오른 뒤에는 최고가를 따라감", (high.stop_price, high.stop_code) == (round_price("US", 102 * 0.985, "SELL"), "TRAILING_STOP"))
    swing = row(engine.decide(cfg, view, state_of(positions=[position(method="swing_repeat")])))
    check("밤을 넘기는 기법은 넓은 손절(8%)", swing.stop_price == 92.0 and swing.target_price == 105.0, str(swing))

    method = METHODS["swing_repeat"]
    p = default_params(method.spec.params, "US")
    x = view.symbols["AAA"].ctx

    def price(last=None, **changes):
        return round(method.entry(x, {**p, **changes}, DAY, now, last).signal.price, 4)

    sold = LastExit("swing_repeat", 100.0, 1, "2026-01-02", 3, "METHOD_EXIT")
    near = round(100.6 * 1.001, 4)
    check("판 적이 없으면 지금 가격 근처", price() == near)
    check("다른 기법으로 판 것은 치지 않음", price(replace(sold, method_id="vwap_reversion")) == near)
    check("판 뒤에는 판 가격보다 5% 낮게", price(sold) == 95.0)
    check("3일 기다렸으면 지금 가격에", price(sold, wait_days=3) == near and price(sold, wait_days=4) == 95.0)
    check("판 가격보다 0.5% 오르면 따라 사기", price(sold, chase_up_pct=0.5) == near and price(sold, chase_up_pct=1.0) == 95.0)


# ---------------------------------------------------------------------------
# E-9, 문장
# ---------------------------------------------------------------------------
TRADING_DIR = os.path.join(PROJECT_ROOT, "core", "trading")
PURE_FILES = ["models.py", "indicators.py", "filters.py", "guards.py", "engine.py", "fills.py"]


def test_needed_bars():
    """준비할 봉 수: 켠 기법과 거르개를 계산할 수 있는 만큼"""
    check("기본은 판단 봉 400, 일봉 300", engine.needed_bars(make_cfg()) == (400, 300))
    far = {"methods__trend_pullback__params__slow": 200, "methods__macd_turn__params__slow": 80,
           "methods__macd_turn__params__signal": 30}
    on = make_cfg(on=("trend_pullback", "macd_turn"), **far)
    off = make_cfg(on=("vwap_reversion",), **far)
    check("기간이 긴 값을 켜면 늘어남", engine.needed_bars(on) == (600, 331), str(engine.needed_bars(on)))
    check("꺼 둔 기법은 세지 않음", engine.needed_bars(off) == (400, 300))
    check("꺼 두었어도 그 기법으로 산 종목이 있으면 셈", engine.needed_bars(off, ["trend_pullback"]) == (600, 300))
    adx = make_cfg(on=("vwap_reversion", "ma_trend"), filters__adx__on=True, filters__adx__params__period=100)
    check("켠 거르개도 셈(ADX 기간 100 → 500)", engine.needed_bars(adx) == (500, 500))
    rsi = make_cfg(on=("rsi2_dip",), filters__rsi__on=True, filters__rsi__params__period=100)
    check("그 기법에 쓰지 않는 거르개는 세지 않음", engine.needed_bars(rsi) == (400, 300))

    # 이만큼 주면 실제로 계산되고, 하나 모자라면 자료 부족
    days = [market_day(d) for d in trading_dates(9)]
    bars = walk(3, days)
    need, _ = engine.needed_bars(on)
    p, method = on.methods["trend_pullback"].params, METHODS["trend_pullback"]
    for count, short in ((need, False), (need - 1, True)):
        part = Bars(*(getattr(bars, k)[-count:].copy() for k in ("t", "o", "h", "l", "c", "v", "day")), bars.source)
        ids = [c.id for c in method.entry(SymbolCtx(part, count - 1, days[-1]), p, days[-1], days[-1].close_ts, None).checks]
        check(f"봉 {count}개: 자료 부족 {'맞음' if short else '아님'}", (ids == ["data_short"]) == short, str(ids))


# 네트워크나 옛 코드와 이어지는 파일. 나머지(판단하고 계산하는 파일)는 이 파일들을 import 하지 않습니다
CONNECTED_FILES = {"toss_client.py", "market_data.py", "accounts.py", "paper_runner.py", "notify.py", "status.py",
                   "live_orders.py", "live_runner.py", "live_preflight.py", "live_lease.py", "legacy_import.py", "lab/job.py"}


def test_imports():
    """E-9 import 규칙: 판단하고 계산하는 파일은 표준 라이브러리와 numpy 만"""
    files = [os.path.join(root, name) for root, _d, names in os.walk(TRADING_DIR) for name in names if name.endswith(".py")]
    allowed = set(sys.stdlib_module_names) | {"numpy"}
    outside_world = {"time", "random", "secrets", "socket", "subprocess", "os", "io", "requests"}
    connected = {"core.trading." + name[:-3].replace("/", ".") for name in CONNECTED_FILES}
    for path in sorted(files):
        name = os.path.relpath(path, TRADING_DIR).replace(os.sep, "/")
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module)
                modules |= {f"{node.module}.{alias.name}" for alias in node.names if node.module.startswith("core.trading")}
        bad = {m for m in modules if m.split(".")[0] not in allowed and not m.startswith("core.trading")}
        if name in CONNECTED_FILES:
            bad -= {m for m in modules if m.split(".")[0] in ("requests", "core")}       # pandas·dotenv 는 여기서도 쓰지 않음
        else:
            bad |= modules & connected
        if name in PURE_FILES or name.startswith("methods/"):
            bad |= {m for m in modules if m.split(".")[0] in outside_world}
            bad |= {node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute) and node.func.attr in ("now", "utcnow", "today")}
        check(f"{name}", not bad, str(bad))
    code = ("import sys, core.trading.engine, core.trading.ledger, core.trading.config_schema\n"
            "bad = {'pandas', 'requests', 'dotenv', 'config', 'core.vwap'} & set(sys.modules)\n"
            "sys.exit(str(bad) if bad else 0)")
    run = subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT, capture_output=True, text=True)
    check("엔진을 불러도 pandas·requests·config·core.vwap 이 딸려 오지 않음", run.returncode == 0, run.stderr)


BANNED_WORDS = ("신호", "포지션", "파라미터", "시그널", "레버", "None", "nan")


def test_words():
    """사용자에게 보이는 문장: 쉬운 말, 빈 문장 없음"""
    texts = []
    for spec in [m.spec for m in METHODS.values()]:
        texts += [spec.name, spec.summary, spec.how_buy, spec.how_sell, spec.good_when, spec.bad_when]
    for spec in [*(m.spec for m in METHODS.values()), *(f.spec for f in FILTERS.values()), *GUARDS.values()]:
        texts += [spec.name, spec.summary] + [p.label for p in spec.params]
        check(f"{spec.name}: 설명 문장이 있음", all((spec.name, spec.summary)))
        texts += [p.help for p in spec.params if p.help]
    texts += list(engine._TEXT.values()) + list(fills.STOP_REASONS.values())

    days = [market_day(d) for d in trading_dates(5)]
    data = {s: walk(n, days) for n, s in enumerate(("AAA", "BBB", "CCC"), start=30)}

    def watch(view, state, decision):
        texts.append(decision.account_reason)
        for r in decision.symbols:
            texts.append(r.reason)
            texts.extend(c.label for rows in r.checks.values() for c in rows)
            texts.extend(c.note for rows in r.checks.values() for c in rows if not c.ok and c.note)
            if r.reason_code not in REASON_CODES or r.stop_code not in (None, *REASON_CODES):
                texts.append("")
        texts.extend(i.reason for i in decision.intents)

    daily = SymbolCtx(daily_bars("2026-01-05"), 29, days[0])
    long_days = [market_day(d) for d in trading_dates(400, "2024-01-02")]
    long = {s: bars_of([(d.open_ts, *row, day_number(d.date)) for d, row in zip(long_days, _daily_walk(400, n))])
            for n, s in enumerate(("AAA", "BBB", "CCC"), start=40)}
    for on in [(m,) for m in METHODS] + [tuple(METHODS)]:
        for wrap in (lambda raw: raw, all_filters):
            cfg, errors = validate_config(wrap(make_raw(symbols=("AAA", "BBB", "CCC"), on=on, limits__max_positions=1,
                                                        guards__trailing__on=True)))
            assert not errors, errors
            simulate(cfg, data, days, daily=daily, watch=watch)
            simulate_daily(cfg, long, long_days, 1, long["AAA"], watch=watch)
    bad = sorted({t for t in texts if not t or "{" in t.replace("{method}", "") and t not in engine._TEXT.values()
                  or any(word in t for word in BANNED_WORDS)})
    check(f"문장 {len(set(texts))}가지에 쓰지 않기로 한 말이나 빈 문장이 없음", not bad, str(bad[:5]))
    check("검사 목록이 틀렸을 때의 문장이 있음(no_entry)", no_entry(Check("a", "가", 1, 2, "<", False, note="이유")).reason == "이유")


if __name__ == "__main__":
    sys.exit(finish([
        test_no_lookahead, test_whole_decision_no_lookahead, test_daily_decision_no_lookahead, test_indicators, test_pure,
        test_order_of_rules, test_user_sell, test_flatten_every_market, test_day_start, test_slots, test_reprice,
        test_order_limit, test_method_off_and_removed, test_once_per_day_and_breakout, test_trailing_and_swing,
        test_needed_bars, test_imports, test_words]))
