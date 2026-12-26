"""
기법 시험(core/trading/lab: method_test, worker, job) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다. 설계 10.3장, 13장.

  계산  손으로 따라간 작은 예, 판단 엔진 시험의 모의 진행과 같은 거래, 앞날을 보지 않음(봉이 제각각 빠져 있어도),
        장부와 마지막 금액, 기법을 모두 끔, 비용, 시장 방향 거르개, 안내 문장과 곡선
  작업  자식의 환경변수·import 목록, 시간 초과와 취소 때 끝내기, 동시 1개, 재시작 뒤 정리, 폴더 5개, 크기 상한,
        받지 못한 시세 알리기, 자식 결과를 확인하고 받기

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_job.py
"""
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 이 import 가 네트워크 차단과 운영 data/ 해시 확인을 함께 켭니다
from test_trading_engine import (LIVELY, NET_ATTEMPTS, NO_FILTERS, PROJECT_ROOT, bars_of, check, finish, head,  # noqa: E402
                                 make_cfg, make_raw, market_day, simulate, simulate_daily, trading_dates, walk)

import numpy as np  # noqa: E402
import requests  # noqa: E402


def _blocked_request(self, method, url, *a, **kw):
    NET_ATTEMPTS.append(str(url).split("?")[0])
    raise RuntimeError("테스트: 네트워크 금지")


requests.sessions.Session.request = _blocked_request

from core.trading import engine  # noqa: E402
from core.trading.indicators import SymbolCtx  # noqa: E402
from core.trading.lab import job, method_test  # noqa: E402
from core.trading.lab.method_test import SymbolData, TestData, headline, run_method_test, uses_daily  # noqa: E402
from core.trading.lab.metrics import LabError  # noqa: E402
from core.trading.market_data import HistoryError, HistoryRef, MarketData  # noqa: E402
from core.trading.methods.registry import METHODS  # noqa: E402
from core.trading.toss_client import TossClient  # noqa: E402
from core.trading.models import day_number  # noqa: E402

TEMP = tempfile.mkdtemp(prefix="trading_job_test_")
KEYS = ("t", "o", "h", "l", "c", "v", "day")
logging.getLogger("vwap_bot").addHandler(logging.NullHandler())
logging.getLogger("vwap_bot").propagate = False


def near(a, b, tol=1e-4):
    return a is not None and abs(a - b) <= tol


def keep(bars, mask):
    return type(bars)(*(getattr(bars, k)[mask] for k in KEYS), bars.source)


def daily_walk(dates, seed, price=100.0, vol=0.02):
    """날짜마다 하나씩, 제멋대로 움직이는 일봉."""
    rng = np.random.default_rng(seed)
    rows = []
    for date in dates:
        o = price * (1 + rng.normal(0, vol / 3))
        c = o * (1 + rng.normal(0.0005, vol))
        h, l = max(o, c) * (1 + abs(rng.normal(0, vol / 2))), min(o, c) * (1 - abs(rng.normal(0, vol / 2)))
        o, h, l, c = (round(x, 2) for x in (o, h, l, c))
        rows.append((market_day(date).open_ts, o, h, l, c, 1_000_000.0, day_number(date)))
        price = c
    return bars_of(rows)


def flat_daily(dates, closes):
    closes = closes if isinstance(closes, list) else [closes] * len(dates)
    return bars_of([(market_day(d).open_ts, c, c, c, c, 1_000_000.0, day_number(d)) for d, c in zip(dates, closes)])


def data_of(dates, daily, bars=None, index=None, notes=()):
    """dates: 시험 기간의 거래일. daily·bars: {종목: Bars}."""
    symbols = tuple(SymbolData(s, d, bars[s] if bars else None) for s, d in daily.items())
    return TestData(dates[0], dates[-1], tuple(market_day(d) for d in dates), symbols,
                    SymbolData(*index) if index else None, tuple(notes))


def skipped(result, code, rule=None):
    return next((r for r in result["skipped"] if (r["code"], r["filter"]) == (code, rule)), None)


def errors_of(work):
    try:
        work()
    except LabError as e:
        return [x.path for x in e.errors], str(e)
    return [], ""


# ---------------------------------------------------------------------------
# 계산
# ---------------------------------------------------------------------------
HAND_DATES = ["2026-01-05", "2026-01-06"]


def hand(**changes):
    """종목 2개, 이틀, 15분봉. 사팔사팔(+5%에 팔고 −5%에 다시 삼), 한 종목에 40%."""
    values = {"bar": "15m", "limits__position_pct": 40, "limits__cash_reserve_pct": 0, "limits__max_positions": 2,
              "methods__swing_repeat__params__chase_pct": 0.0, "cost__slippage_side_pct": 0.0,
              "cost__limit_fill_buffer_pct": 0.0, **NO_FILTERS, **changes}
    cfg = make_cfg(symbols=("AAA", "BBB"), on=("swing_repeat",), **values)
    one, two = (market_day(d) for d in HAND_DATES)
    before = market_day("2026-01-02")

    def rows(first, *later):
        out = [(before.close_ts - 900, *[first] * 4, 1000.0, day_number(before.date))]
        for d, k, *prices in later:
            out.append((d.open_ts + k * 900, *prices, 1000.0, day_number(d.date)))
        return bars_of(out)

    bars = {"AAA": rows(100.0, (one, 0, 100, 100, 100, 100), (one, 1, 100, 106, 100, 104), (one, 2, 103, 103, 99, 100),
                        (two, 0, 101, 102, 100, 101)),
            "BBB": rows(50.0, (one, 0, 50, 50, 50, 50), (one, 1, 50, 51, 50, 51), (one, 2, 51, 51, 50.5, 51),
                        (two, 0, 51, 52, 51, 52))}
    past = ["2026-01-02", *HAND_DATES]
    return cfg, data_of(HAND_DATES, {"AAA": flat_daily(past, 100.0), "BBB": flat_daily(past, 50.0)}, bars)


def test_hand():
    """손으로 따라간 예: 종목 2개, 이틀"""
    cfg, data = hand()
    r = run_method_test(cfg, 10_000, data)
    # AAA 39주를 100에 삼(4,000 ÷ 100.1), 105에 팖(+187.005), 판 가격의 95%인 99.75에 41주를 다시 삼
    # BBB 79주를 50에 삼(4,000 ÷ 50.05), 52.5에 닿지 않아 끝까지 보유
    rows = {(t["symbol"], t["buy_price"], t["qty"], t["sell_price"], t["open"]) for t in r["trades"]}
    check("거래 3건의 가격과 수량", rows == {("AAA", 100, 39, 105, False), ("AAA", 99.75, 41, None, True),
                                    ("BBB", 50, 79, None, True)}, str(rows))
    sold = next(t for t in r["trades"] if not t["open"])
    check("산 까닭과 판 까닭을 함께", all(t["buy_reason"] for t in r["trades"]) and "팝니다" in sold["reason"], str(sold))
    check("판 거래의 손익 = 39×5 − 3.9 − 4.095", near(sold["pnl"], 187.005), str(sold["pnl"]))
    check("손익률은 낸 돈(3,903.9) 기준", near(sold["pnl_pct"], 187.005 / 3903.9 * 100, 1e-3))
    cash = 10_000 - 3_903.9 - 3_953.95 + 4_095 - 4.095 - 4_089.75 - 4.08975
    s = r["summary"]
    check("마지막 금액 = 현금 + 41×101 + 79×52", near(s["final"], cash + 41 * 101 + 79 * 52), str(s["final"]))
    check("수수료 합", near(s["fees"], 3.9 + 3.95 + 4.095 + 4.08975), str(s["fees"]))
    hold = 5_000 / 100.1 * 101 + 5_000 / 50.05 * 52
    check("그냥 보유 = 반씩 첫 봉 시가에", near(s["hold_final"], hold) and near(s["hold_return_pct"], hold / 100 - 100, 1e-3),
          str(s["hold_final"]))
    check("지금 판다면: 들고 있는 것의 수수료를 뺌", near(s["final_if_sold"], s["final"] - (41 * 101 + 79 * 52) * 0.001))
    check("청산 1번, 이익 1번, 횟수 적음", (s["closes"], s["wins"], s["few_trades"]) == (1, 1, True))
    aaa, bbb, both = r["by_symbol"]["AAA"], r["by_symbol"]["BBB"], r["by_method"]["swing_repeat"]
    check("종목별: 판 것과 안 판 것의 손익을 따로", near(aaa["pnl"], 187.005) and near(aaa["open_pnl"], 41 * (101 - 99.75) - 4.08975)
          and bbb["pnl"] == 0 and near(bbb["open_pnl"], 79 * 2 - 3.95), str((aaa, bbb)))
    check("기법별: 둘을 더하면 전체 손익", near(both["pnl"] + both["open_pnl"], s["final"] - 10_000), str(both))
    check("산 날부터 지난 거래일", {t["symbol"]: t["days"] for t in r["trades"] if t["open"]} == {"AAA": 1, "BBB": 1})
    check("짧은 기간은 판단 봉마다 한 점(시작 1 + 봉 4)", len(r["curve"]) == 5 and r["curve"][0]["equity"] == 10_000)
    first = 10_000 - 3_903.9 - 3_953.95 + 3_900 + 3_950
    check("첫 봉이 끝난 값", near(r["curve"][1]["equity"], first), str(r["curve"][1]))
    check("앞 절반과 뒤 절반을 이으면 전체", near((1 + r["halves"]["first"]["return_pct"] / 100)
                                      * (1 + r["halves"]["second"]["return_pct"] / 100) * 100 - 100, s["return_pct"], 1e-3))

    # 105에 판 뒤 99.75에 다시 사려고 걸어 둔 주문이 닿지 않는 동안(봉 2~5): 새로 건 첫 판단은 세지 않고 그 뒤 3번
    dates = [market_day(d) for d in HAND_DATES]
    quiet = [(dates[0].open_ts + k * 900, *px, 1000.0, day_number(HAND_DATES[0])) for k, px in enumerate(
        [(100, 100, 100, 100), (100, 106, 100, 104), (103, 103, 101, 102), (102, 103, 101, 102), (102, 102, 101, 101), (101, 102, 101, 102)])]
    before = market_day("2026-01-02")
    alone = {"AAA": bars_of([(before.close_ts - 900, 100.0, 100.0, 100.0, 100.0, 1000.0, day_number(before.date)), *quiet])}
    w = run_method_test(replace(cfg, symbols=cfg.symbols[:1]), 10_000,
                        data_of(HAND_DATES[:1], {"AAA": flat_daily(["2026-01-02", HAND_DATES[0]], 100.0)}, alone))
    wait = skipped(w, "ORDER_OPEN")
    check("걸어 둔 매수 주문을 기다린 판단 3번", wait and wait["count"] == 3 and wait["name"] == "주문을 걸어 두고 기다림"
          and wait["example"].startswith("AAA: ") and "$99.75" in wait["example"], str(w["skipped"]))

    dear = run_method_test(hand(cost__fee_buy_pct=0.15, cost__fee_sell_pct=0.15)[0], 10_000, data)
    same = [(t["symbol"], t["buy_ts"], t["buy_price"], t["qty"], t["sell_ts"]) for t in dear["trades"]] == [
        (t["symbol"], t["buy_ts"], t["buy_price"], t["qty"], t["sell_ts"]) for t in r["trades"]]
    check("수수료를 올리면 같은 거래에서 덜 벎", same and dear["summary"]["final"] < s["final"] - 7)
    check("그냥 보유도 비용만큼 줄어듦", dear["summary"]["hold_final"] < s["hold_final"])


def test_korean_close():
    """국내: 하루 끝 값은 종가 단일가까지 봄. 그 시간에는 사고팔지 않음"""
    dates = ["2026-01-05", "2026-01-06"]
    one, two = (market_day(d, "KR") for d in dates)
    rows = [(d.open_ts + minute * 60, *[price] * 4, 1000.0, day_number(d.date)) for d, minute, price in (
        (one, 0, 10_000.0), (one, 5, 10_000.0), (one, 385, 11_000.0), (two, 0, 10_100.0), (two, 385, 10_900.0))]
    cfg = make_cfg(market="KR", symbols=("999001",), on=("swing_repeat",), methods__swing_repeat__params__chase_pct=0.0,
                   limits__position_pct=100, cost__slippage_side_pct=0.0, cost__fee_buy_pct=0.0, **NO_FILTERS)
    daily = bars_of([(market_day(d, "KR").open_ts, *[10_000.0] * 4, 1000.0, day_number(d)) for d in ("2026-01-02", *dates)])
    data = TestData(dates[0], dates[1], (one, two), (SymbolData("999001", daily, bars_of(rows)),))
    r = run_method_test(cfg, 1_000_000, data)
    trade = r["trades"][0]
    cash = 1_000_000 - trade["qty"] * 10_000
    check("5% 오르면 파는 설정이지만 단일가 11,000원에는 팔지 않음", (len(r["trades"]), trade["open"], trade["buy_price"]) == (1, True, 10_000))
    ends = {p["t"]: p for p in r["curve"]}
    check("첫날 끝 값 = 단일가 11,000원", near(ends[one.close_ts]["equity"], cash + trade["qty"] * 11_000), str(r["curve"]))
    check("마지막 금액과 그냥 보유도 단일가 10,900원", near(r["summary"]["final"], cash + trade["qty"] * 10_900)
          and near(r["summary"]["hold_final"], 1_090_000), str(r["summary"]))


# 하루 지난 것은 팔아 자리를 비웁니다(며칠치 자료에서도 거래가 많이 나오게)
TURNOVER = {"guards__max_hold__on": True, "guards__max_hold__params__days": 1}


def fills_of(result):
    """거래 목록 → {(시각, 종목, 방향, 수량, 가격)}"""
    out = set()
    for t in result["trades"]:
        out.add((t["buy_ts"], t["symbol"], "BUY", t["qty"], t["buy_price"]))
        if not t["open"]:
            out.add((t["sell_ts"], t["symbol"], "SELL", t["qty"], t["sell_price"]))
    return out


INTRADAY = tuple(k for k, m in METHODS.items() if m.spec.timeframe == "intraday")
DAILY = tuple(k for k, m in METHODS.items() if m.spec.timeframe == "daily")


def test_same_as_engine():
    """판단 엔진 시험의 모의 진행과 같은 거래"""
    dates = trading_dates(12)
    days = [market_day(d) for d in dates]
    names = ("AAA", "BBB", "CCC")
    cfg = make_cfg(symbols=names, on=INTRADAY, **LIVELY, **NO_FILTERS, **TURNOVER)
    bars = {s: walk(n, days) for n, s in enumerate(names, start=70)}
    start = 4 * 78
    _state, done = simulate(cfg, bars, days, start=start)
    r = run_method_test(cfg, 100_000.0, data_of(dates[4:], {s: flat_daily(dates, 100.0) for s in names}, bars))
    want = {(f.ts, f.symbol, f.side, f.qty, f.price) for _d, f in done}
    check(f"장중 기법 전부, 5분봉: 체결 {len(want)}건이 같음", len(want) > 30 and fills_of(r) == want)

    dates = trading_dates(500, "2024-01-02")
    days = [market_day(d) for d in dates]
    long = {s: daily_walk(dates, n) for n, s in enumerate(names, start=80)}
    index = daily_walk(dates, 99)
    cfg = make_cfg(symbols=names, on=DAILY, filters__market_trend__on=True)
    check("일봉 기법만 켜면 일봉으로 돎", uses_daily(cfg) and not uses_daily(make_cfg(on=("ma_trend", "vwap_reversion"))))
    check("장 마감 전에 모두 정리하는 설정이면 판단 봉으로 돎",
          not uses_daily(make_cfg(on=("ma_trend",), guards__flatten__params__scope="all")))
    _state, done = simulate_daily(cfg, long, days, 260, index)
    r = run_method_test(cfg, 100_000.0, data_of(dates[260:], long, index=("SPY", index)))
    want = {(f.ts, f.symbol, f.side, f.qty, f.price) for _d, f in done}
    check(f"일봉 기법 전부: 체결 {len(want)}건이 같음", len(want) > 20 and fills_of(r) == want)
    check("일봉으로 계산했다는 안내", any(n.startswith("일봉으로 계산했습니다") for n in r["notes"]) and r["data"]["bar"] == "1d")


def mixed_case(seed=5, count=14, drop=0.15, daily_loss=5):
    """종목마다 봉이 서로 다르게 빠져 있는 자료와, 모든 기법·거르개를 켠 설정."""
    names = ("AAA", "BBB", "CCC")
    dates = trading_dates(count)
    days = [market_day(d) for d in dates]
    old = trading_dates(300, "2024-11-11")
    old = [d for d in old if d < dates[0]]
    rng = np.random.default_rng(seed)
    bars, daily = {}, {}
    for n, s in enumerate(names):
        full = walk(seed * 10 + n, days)
        bars[s] = keep(full, rng.random(len(full.t)) > drop)
        daily[s] = daily_walk(old + dates, seed * 20 + n)
    cfg = make_cfg(symbols=names, on=tuple(METHODS), **LIVELY, filters__market_trend__on=True,
                   filters__market_trend__params__n=10, limits__daily_loss_pct=daily_loss, limits__position_pct=33, **TURNOVER)
    return cfg, dates, daily, bars, ("SPY", daily_walk(old + dates, seed * 30, vol=0.01))


def later_changed(bars, cut, seed):
    """cut 부터의 봉을 다른 값으로 바꾸고 일부는 없앱니다."""
    rng = np.random.default_rng(seed)
    late = bars.t >= cut
    scale = np.where(late, rng.uniform(0.7, 1.4, len(bars.t)), 1.0)
    cols = {k: getattr(bars, k) * scale for k in ("o", "h", "l", "c", "v")}
    return keep(replace(bars, **cols), ~late | (bars.t == cut) | (rng.random(len(bars.t)) > 0.3))


def watched_run(cfg, data):
    """(체결, {판단 시각: 판단}). 판단에는 검사 목록의 숫자까지 들어 있어 아주 작은 차이도 드러납니다."""
    seen, real = {}, engine.decide

    def decide(cfg_, view, state, *more):
        seen[view.now] = real(cfg_, view, state, *more)
        return seen[view.now]

    engine.decide = decide
    try:
        return fills_of(run_method_test(cfg, 100_000.0, data)), seen
    finally:
        engine.decide = real


def same_until(base, other, cut):
    """cut 앞의 체결과, cut 에 내린 판단까지 같은지. cut 에 시작하는 봉은 그때의 판단이 볼 수 없는 봉입니다."""
    def part(run):
        return {f for f in run[0] if f[0] < cut}, {t: d for t, d in run[1].items() if t <= cut}
    return part(base) == part(other) and cut in base[1] and cut in other[1]


def test_no_lookahead():
    """앞날을 보지 않음: 뒤쪽 봉을 바꿔도 앞쪽 거래는 그대로"""
    cfg, dates, daily, bars, index = mixed_case()
    whole = data_of(dates[5:], daily, bars, index)
    base = watched_run(cfg, whole)
    check(f"거래가 충분히 있음({len(base[0])}건)", len(base[0]) > 40)
    cases = []
    for number, offset in ((8, 0), (9, 7 * 300), (10, 40 * 300), (12, 77 * 300)):
        cut = market_day(dates[number]).open_ts + offset
        # 그날의 일봉은 다음 거래일부터 보이므로, 자른 날의 일봉도 바꿉니다
        start = market_day(dates[number]).open_ts
        cases.append((cut, data_of(
            dates[5:], {s: later_changed(d, start, 1) for s, d in daily.items()},
            {s: later_changed(b, cut, n) for n, (s, b) in enumerate(bars.items())}, (index[0], later_changed(index[1], start, 2)))))
        other = watched_run(cfg, cases[-1][1])
        check(f"{dates[number]} 장 시작 {offset // 60}분 뒤부터 바꿈: 앞의 체결 {sum(f[0] < cut for f in base[0])}건과 "
              "그 순간의 판단까지 그대로, 뒤는 달라짐", same_until(base, other, cut) and other[0] != base[0])
    limit = market_day(dates[9]).open_ts
    short = watched_run(cfg, data_of(dates[5:9], daily, {s: head(b, int(np.searchsorted(b.t, limit))) for s, b in bars.items()},
                                     index))
    check("뒤가 아예 없는 자료로 돌려도 같음", short[0] == {f for f in base[0] if f[0] < limit}
          and short[1] == {t: d for t, d in base[1].items() if t < limit})

    # 이 시험이 잘못을 정말 잡는지: 지금 막 시작하는 봉, 오늘의 일봉을 일부러 보게 합니다
    feed, view, begin = method_test._Feed, method_test._Feed.view, method_test._Feed.begin

    def peek_bar(self, now, day, previous):
        out = view(self, now, day, previous)
        return replace(out, ctx=SymbolCtx(self.bars, min(self.next, len(self.bars.t) - 1), day, self.cache))

    def peek_day(self, day, number):
        begin(self, day, number)
        today = min(int(np.searchsorted(self.daily.day, number)), len(self.daily.day) - 1)
        self.past = SymbolCtx(self.daily, today, day, self.daily_cache)

    for name, key, wrong in (("지금 시작하는 봉", "view", peek_bar), ("오늘의 일봉", "begin", peek_day)):
        setattr(feed, key, wrong)
        try:
            bad = watched_run(cfg, whole)
            caught = [not same_until(bad, watched_run(cfg, data), cut) for cut, data in cases]
        finally:
            feed.view, feed.begin = view, begin
        check(f"일부러 {name}을 보게 하면 모두 잡아냄", all(caught), str(caught))

    dates = trading_dates(420, "2024-01-02")
    daily = {s: daily_walk(dates, n) for n, s in enumerate(("AAA", "BBB"), start=40)}
    cfg = make_cfg(symbols=("AAA", "BBB"), on=DAILY)
    base = watched_run(cfg, data_of(dates[260:], daily))
    cut = market_day(dates[340]).open_ts
    other = watched_run(cfg, data_of(dates[260:], {s: later_changed(d, cut, 3) for s, d in daily.items()}))
    check("일봉으로 돌 때: 앞의 체결과 그날의 판단까지 그대로", same_until(base, other, cut) and base[0] != other[0]
          and sum(f[0] < cut for f in base[0]) > 5)


def test_money_adds_up():
    """돈이 맞아떨어짐: 거래 목록·장부·마지막 금액, 한 점씩의 곡선"""
    cfg, dates, daily, bars, index = mixed_case(seed=6, daily_loss=0.5)
    r = run_method_test(cfg, 100_000.0, data_of(dates[5:], daily, bars, index))
    s = r["summary"]
    check("거래마다의 손익 합 = 마지막 금액 − 시작 금액", near(sum(t["pnl"] for t in r["trades"]), s["final"] - 100_000, 0.01))
    check("기법별·종목별 청산 수의 합 = 전체", s["closes"] == sum(m["closes"] for m in r["by_method"].values())
          == sum(m["closes"] for m in r["by_symbol"].values()) == r["trades_total"] - s["open_positions"])
    check("30번보다 적은 기법에 표시", all(m["few_trades"] == (m["closes"] < 30) for m in r["by_method"].values()))
    for title, cut in (("다 팔고 끝남", r), ("안 판 것이 남음", run_method_test(cfg, 100_000.0, data_of(dates[5:13], daily, bars, index)))):
        s2 = cut["summary"]
        sums = [sum(m["pnl"] + m["open_pnl"] for m in cut[k].values()) for k in ("by_method", "by_symbol")]
        check(f"안 판 것까지 더하면 기법별 합 = 종목별 합 = 전체 손익({title})", all(near(x, s2["profit"], 0.001) for x in sums)
              and (s2["open_positions"] > 0) == any(m["open_pnl"] for m in cut["by_symbol"].values()) == (cut is not r),
              str((sums, s2["profit"], s2["open_positions"])))
    check("거래일마다 한 점(시작 포함)", len(r["curve"]) == len(dates[5:]) + 1 and r["curve"][-1]["equity"] == round(s["final"], 4))
    check("최대 하락은 장중까지 봐서 거래일 점으로 잰 것보다 작지 않음",
          s["max_drawdown_pct"] <= min(p["equity"] / max(q["equity"] for q in r["curve"][:i + 1]) - 1
                                       for i, p in enumerate(r["curve"])) * 100 + 1e-6)
    check("하루 손실 한도로 쉰 날을 셈", r["days_halted"] >= 1 and any("쉰 날" in n for n in r["notes"]), str(r["days_halted"]))
    check("결과를 JSON 으로 적을 수 있고 부모의 확인을 통과", job._looks_right(json.loads(json.dumps(r, allow_nan=False))))

    book_check = method_test._match_ledger
    seen = []
    method_test._match_ledger = lambda state, book: (book_check(state, book), seen.append(state.cash),
                                                     setattr(state, "cash", state.cash + 1), book_check(state, book))
    try:
        run_method_test(cfg, 100_000.0, data_of(dates[5:], daily, bars, index))
        caught = False
    except RuntimeError:
        caught = True
    finally:
        method_test._match_ledger = book_check
    check("장부와 1달러라도 다르면 결과를 내지 않음", caught and len(seen) == 1)


def test_nothing_on():
    """기법을 모두 끔"""
    dates = trading_dates(40)
    r = run_method_test(make_cfg(on=()), 10_000, data_of(dates[20:], {"AAA": daily_walk(dates, 3)}))
    check("거래 0건, 수익률 0%, 하락 0%", (r["trades"], r["summary"]["return_pct"], r["summary"]["max_drawdown_pct"]) == ([], 0, 0))
    check("한 번도 사지 않았다는 문장", r["headline"].startswith("한 번도 사지 않아 $10,000.00 그대로입니다."), r["headline"])
    check("그냥 보유는 계산함", r["summary"]["hold_return_pct"] != 0)


def test_market_filter():
    """시장 방향 거르개: 전 거래일까지의 지수로 막음"""
    dates = trading_dates(16)
    period = dates[12:]
    bars = {"AAA": walk(1, [market_day(d) for d in dates[11:]])}
    daily = {"AAA": flat_daily(dates, 100.0)}
    cfg = make_cfg(on=("swing_repeat",), **NO_FILTERS, filters__market_trend__on=True, filters__market_trend__params__n=10)
    # 지수: 12번째 날까지 평균 아래, 시험 첫날에 크게 올라 둘째 날부터 평균 위
    index = flat_daily(dates, [100.0 + n for n in range(10)] + [90.0, 90.0] + [150.0] * 4)
    r = run_method_test(cfg, 10_000, data_of(period, daily, bars, ("SPY", index)))
    first_buy = min(t["buy_ts"] for t in r["trades"])
    second = market_day(period[1])
    check("지수가 평균 아래인 첫날은 사지 않고 다음 날 삼", second.open_ts <= first_buy < second.close_ts)
    row = skipped(r, "FILTERED", "market_trend")
    check("막은 거르개의 이름과 횟수(첫날 78봉)", row and row["count"] == 78 and "시장 방향" in row["name"], str(row))

    changed = replace(index, **{k: np.where(index.day >= day_number(period[1]), 10.0, getattr(index, k)) for k in "ohlc"})
    other = run_method_test(cfg, 10_000, data_of(period, daily, bars, ("SPY", changed)))
    check("둘째 날 지수가 폭락해도 둘째 날 매수는 그대로(그날 값은 못 봄)", min(t["buy_ts"] for t in other["trades"]) == first_buy)
    paths, _text = errors_of(lambda: run_method_test(cfg, 10_000, data_of(period, daily, bars)))
    check("지수 자료 없이는 계산하지 않음", paths == ["filters.market_trend"])


def test_notes():
    """안내: 준비 자료 부족, 늦게 시작·일찍 끝난 종목, 끊긴 시세, 늘 붙는 문장"""
    dates = trading_dates(12)
    days = [market_day(d) for d in dates]
    names = ("AAA", "BBB", "CCC")
    bars = {s: walk(n, days) for n, s in enumerate(names, start=20)}
    bars["BBB"] = keep(bars["BBB"], bars["BBB"].t >= days[4].open_ts)
    bars["CCC"] = keep(bars["CCC"], bars["CCC"].t < days[8].open_ts)
    cfg = make_cfg(symbols=names, on=("trend_pullback", "swing_repeat"), **NO_FILTERS, limits__max_positions=1)
    daily = {s: flat_daily(dates, 100.0) for s in names}
    r = run_method_test(cfg, 10_000, data_of(dates, daily, bars, notes=("판단 봉 시세 출처: Yahoo (AAA)",)))
    text = "\n".join(r["notes"])
    only = run_method_test(make_cfg(symbols=names, on=("trend_pullback",), **NO_FILTERS), 10_000, data_of(dates, daily, bars))
    short = [n for n in only["notes"] if "준비 자료" in n]
    check("준비 자료가 모자란 기간(180봉 = 2.3일). 시세가 끊긴 날은 넣지 않음", len(short) == 2
          and short[0].startswith(f"AAA, CCC: '추세 눌림목' 기법에 쓸 준비 자료가 모자라 {dates[0]}~{dates[1]} 가운데 2거래일")
          and short[1].startswith(f"BBB: '추세 눌림목' 기법에 쓸 준비 자료가 모자라 {dates[4]}~{dates[5]} 가운데 2거래일"), str(short))
    check("자료가 모자라지 않은 기법은 적지 않음", "'사팔사팔' 기법에 쓸" not in text)
    check("늦게 시작한 종목", f"BBB: 시세가 {dates[4]}에 시작합니다" in text)
    check("일찍 끝난 종목", f"CCC: 시세가 {dates[7]}에 끝납니다" in text)
    check("시세 출처, 횟수 적음, 고른 종목, 배당 안내", all(w in text for w in ("출처: Yahoo", "우연일 수", "지금 고른 것", "배당은")))
    check("끊긴 시세로는 사지 않음", skipped(r, "DATA_STALE")["example"].startswith("CCC"))
    check("자리가 없어 못 산 횟수", skipped(r, "NO_SLOT")["count"] > 0)
    check("사유마다 문장 예와 이름", all(s["example"] and s["name"] != s["code"] for s in r["skipped"]), str(r["skipped"]))

    # BBB 는 5번째 날 첫 봉에 산 것으로, 그전에는 현금으로 셉니다
    share = 10_000 / 3 / (1.00025 * 1.001)
    want = sum(share / b.o[0] * b.c[-1] for b in bars.values())
    check("그냥 보유: 종목마다 자기 첫 봉에", near(r["summary"]["hold_final"], want, 0.01))


def test_words_and_curve():
    """맨 위 문장과 곡선 솎기"""
    want = "처음 돈 $10,000.00, 마지막 금액 $10,214.00입니다(+2.1%). 그냥 나눠 사 두었다면 +5.3%라서 3.2%포인트 덜 벌었습니다."
    check("덜 벌었을 때", headline("US", 10_000, 10_214, 2.14, 5.3, True) == want, headline("US", 10_000, 10_214, 2.14, 5.3, True))
    for mine, other, end in ((5, 2, "3.0%포인트 더 벌었습니다."), (-1, -5, "4.0%포인트 덜 잃었습니다."),
                             (-5, -1, "4.0%포인트 더 잃었습니다."), (-1, 3, "4.0%포인트 뒤졌습니다."), (1, 1, "거의 같습니다.")):
        text = headline("KR", 1e6, 1e6 * (1 + mine / 100), mine, other, True)
        check(f"{mine}% 대 {other}%", text.endswith(end) and text.startswith("처음 돈 1,000,000원, 마지막 금액 "), text)
    points = [(i, 100.0, 100.0) for i in range(5_000)]
    points[1234], points[3333], points[77] = (1234, 250.0, 100.0), (3333, 10.0, 100.0), (77, 100.0, 300.0)
    thin = method_test._thin(points)
    check("600점 이하, 처음·끝·최고·최저를 남김", len(thin) <= 600 and {0, 77, 1234, 3333, 4999} <= {p["t"] for p in thin})
    check("시각 순서", all(a["t"] < b["t"] for a, b in zip(thin, thin[1:])))


# ---------------------------------------------------------------------------
# 작업
# ---------------------------------------------------------------------------
class FakeMarket:
    """시세 저장소 대신. {(종목, 봉): Bars} 에서 기간을 잘라 파일로 줍니다."""

    def __init__(self, table, wait=0.0, lose=0):
        self.table, self.wait, self.lose = table, wait, lose
        self.calls = []
        self.folder = tempfile.mkdtemp(dir=TEMP)

    def history(self, market, symbol, bar, start, end, progress=None):
        self.calls.append((symbol, bar, start, end))
        bars = self.table.get((symbol, bar))
        if bars is None:
            raise HistoryError(symbol, "시세를 주는 곳에 연결하지 못했거나 자료가 없습니다. 잠시 뒤 다시 해 주세요.")
        until = time.monotonic() + self.wait
        while time.monotonic() < until:
            time.sleep(0.02)
            progress(0.5)
        part = keep(bars, (bars.day >= day_number(start)) & (bars.day <= day_number(end)))
        path = os.path.join(self.folder, f"{len(self.calls)}.npz")
        np.savez(path, **{k: getattr(part, k) for k in KEYS})
        if self.lose:
            self.lose -= 1
            os.remove(path)
        progress(1.0)
        return HistoryRef(market, symbol, bar, path, "yahoo", len(part.t), int(part.t[0]) if len(part.t) else 0,
                          int(part.t[-1]) if len(part.t) else 0, ["시세 출처: Yahoo"])

    def market_day(self, market, date, priority=2, fetch=True):
        return replace(market_day(date, market), source="toss")


def small_market(**more):
    dates = trading_dates(30)
    days = [market_day(d) for d in dates]
    table = {}
    for n, s in enumerate(("AAA", "BBB")):
        table[(s, "5m")] = walk(n, days)
        table[(s, "1d")] = daily_walk(dates, n)
    table[("SPY", "1d")] = daily_walk(dates, 9)
    return FakeMarket(table, **more), dates


def manager(market, **more):
    return job.JobManager(market, tempfile.mkdtemp(dir=TEMP), **more)


def wait_done(jobs, job_id, limit=60):
    until = time.monotonic() + limit
    seen = []
    while time.monotonic() < until:
        now = jobs.status(job_id)
        seen.append((now["state"], now["pct"]))
        if now["state"] not in job.ACTIVE:
            return now, seen
        time.sleep(0.02)
    return now, seen


RAW = {"symbols": ("AAA", "BBB"), "on": ("vwap_reversion",), **LIVELY}


def fake_worker(body):
    """자식 대신 돌릴 짧은 스크립트. folder 와 os·sys·json·time 을 쓸 수 있습니다."""
    path = os.path.join(TEMP, f"worker_{time.monotonic_ns()}.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write("import json, os, sys, time\nfolder = sys.argv[1]\n" + body)
    return path


class Swapped:
    """job.WORKER 를 잠시 바꿉니다."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.old, job.WORKER = job.WORKER, self.path

    def __exit__(self, *_):
        job.WORKER = self.old


def test_whole_job():
    """처음부터 끝까지: 내려받기 → 자식 → 결과"""
    market, dates = small_market()
    jobs = manager(market)
    raw = make_raw(**RAW, filters__market_trend__on=True, filters__market_trend__params__n=10)
    write = job.storage.write_json

    def slow(path, data):                       # 디스크가 바쁠 때
        if data.get("state") == "done":
            time.sleep(0.5)
        write(path, data)
    job.storage.write_json = slow
    try:
        job_id = jobs.start(raw, 10_000, dates[15], dates[-1])
        done, seen = wait_done(jobs, job_id)
        saved = job.storage.read_json(os.path.join(jobs._folder, job_id, "job.json"))
    finally:
        job.storage.write_json = write
    check("끝남", done["state"] == "done" and done["pct"] == 100, str({k: v for k, v in done.items() if k != "result"}))
    check("끝났다고 알린 때에는 이미 저장돼 있음", saved["state"] == "done", saved["state"])
    check("진행률이 줄어들지 않음", all(a[1] <= b[1] for a, b in zip(seen, seen[1:])))
    result = done["result"]
    check("거래가 있고 출처 안내가 모임", result["trades_total"] > 0 and "판단 봉 시세 출처: Yahoo (AAA, BBB)" in result["notes"],
          str(result["notes"]))
    check("넣은 설정을 함께 돌려줌(가상 계좌 만들기용)", make_cfg(**{k: v for k, v in RAW.items()}).to_dict()["methods"]
          == done["input"]["config"]["methods"] and done["input"]["cash"] == 10_000)
    need = engine.needed_bars(make_cfg(**RAW))
    asked = {(s, bar): start for s, bar, start, _end in market.calls}
    check("받은 것: 종목마다 판단 봉과 일봉, 지수 일봉", set(asked) == {("AAA", "5m"), ("BBB", "5m"), ("AAA", "1d"), ("BBB", "1d"), ("SPY", "1d")})
    check("준비 봉까지 앞당겨 받음", len(trading_dates(400, asked[("AAA", "1d")])) and
          sum(d < dates[15] for d in trading_dates(400, asked[("AAA", "1d")])) >= need[1]
          and sum(d < dates[15] for d in trading_dates(60, asked[("AAA", "5m")])) * 78 >= need[0])
    folder = os.path.join(jobs._folder, job_id)
    check("끝나면 시세 파일을 지움", not os.path.exists(os.path.join(folder, "bars")))
    check("같은 자료를 직접 계산한 것과 같음", result == json.loads(json.dumps(run_method_test(
        make_cfg(**RAW, filters__market_trend__on=True, filters__market_trend__params__n=10), 10_000, TestData(
            dates[15], dates[-1], tuple(market.market_day("US", d) for d in dates[15:]),
            tuple(SymbolData(s, replace(market.table[(s, "1d")], source="yahoo"), replace(market.table[(s, "5m")], source="yahoo"))
                  for s in ("AAA", "BBB")), SymbolData("SPY", market.table[("SPY", "1d")]), tuple(
                n for n in result["notes"] if "출처" in n))))))
    again = job.JobManager(market, jobs._folder)
    check("서버가 다시 켜져도 끝난 결과를 볼 수 있음", again.recover() == 0 and again.status(job_id)["result"] == result)
    check("번호 형식이 틀리거나 모르는 번호", all(jobs.status(x) is None for x in ("j_000000000000", "../x", "", None, 3, job_id + "\n")))

    daily_only, dates = small_market()
    jobs = manager(daily_only)
    done, _ = wait_done(jobs, jobs.start(make_raw(symbols=("AAA",), on=("volatility_breakout",)), 10_000, dates[25], dates[-1]))
    check("일봉 기법만 켜면 분봉을 받지 않음", done["state"] == "done" and {c[1] for c in daily_only.calls} == {"1d"})


def test_real_market_data():
    """진짜 시세 저장소(통신만 가짜)와 이어 보기: 부르는 방법, 저장 파일 모양, 준비 봉"""
    def yahoo(_url, params):
        step = 86_400 if params["interval"] == "1d" else 300
        rows, day = [], job.mt.local_date("US", params["period1"])
        while job.mt.at("US", day, 0) < params["period2"]:
            hours = job.mt.rule_day("US", day)
            for k, t in enumerate(range(hours.open_ts, hours.close_ts, step) if hours else ()):
                rows.append((t, 100 + (k % 20) * 0.2 + day_number(day) % 5))
            day = job.mt.shift(day, 1)
        rows = [r for r in rows if params["period1"] <= r[0] < params["period2"]]
        price = [p for _t, p in rows]
        quote = {"open": price, "high": [p + 0.3 for p in price], "low": [p - 0.3 for p in price], "close": price,
                 "volume": [1_000_000] * len(rows)}
        return 200, json.dumps({"chart": {"result": [{"timestamp": [t for t, _p in rows], "indicators": {"quote": [quote]}}]}}).encode()

    cache = tempfile.mkdtemp(dir=TEMP)
    now = job.mt.at("US", "2026-12-09", 12)
    market = MarketData(client=TossClient(), yahoo_get=yahoo, cache_dir=cache, now=lambda: now)
    jobs = job.JobManager(market, os.path.join(cache, "jobs"), now=lambda: now)
    raw = make_raw(**RAW, filters__market_trend__on=True, filters__market_trend__params__n=10)
    done, _ = wait_done(jobs, jobs.start(raw, 10_000, "2026-11-30", "2026-12-08"))
    check("끝까지 계산함", done["state"] == "done" and done["result"]["data"]["days"] == 7, done["message"])
    text = "\n".join(done["result"]["notes"])
    check("출처와 장 운영 시간 안내", "시세 출처: Yahoo (AAA, BBB)" in text and "장 운영 시간을 확인하지 못한 날" in text, text)
    check("준비 봉이 모자라지 않음", "준비 자료가 모자라" not in text and done["result"]["trades_total"] > 0, text)
    paths, text = errors_of(lambda: jobs.start(raw, 10_000, "2026-11-30", "2026-12-09"))
    check("아직 끝나지 않은 오늘은 고를 수 없음", paths == ["end"] and "2026-12-08" in text, text)


def test_child_is_closed():
    """자식: 환경변수 허용 목록, import 목록"""
    market, dates = small_market()
    os.environ["TOSS_FAKE_SECRET"] = "보이면-안-됨"
    os.environ["PYTHONPATH"] = TEMP
    probe = fake_worker("json.dump({'env': dict(os.environ), 'cwd': os.getcwd(), 'flags': [sys.flags.isolated, sys.flags.utf8_mode],"
                        " 'path': sys.path}, open('probe.json', 'w', encoding='utf-8'))\nsys.exit(1)\n")
    try:
        jobs = manager(market)
        with Swapped(probe):
            job_id = jobs.start(make_raw(**RAW), 10_000, dates[20], dates[-1])
            wait_done(jobs, job_id)
        folder = os.path.join(jobs._folder, job_id)
        with open(os.path.join(folder, "probe.json"), encoding="utf-8") as f:
            seen = json.load(f)
    finally:
        del os.environ["TOSS_FAKE_SECRET"], os.environ["PYTHONPATH"]
    # Windows 와 파이썬이 스스로 넣는 이름은 부모에게서 온 것이 아닙니다
    extra = {k.upper() for k in seen["env"]} - set(job.ENV_KEYS) - {"__PYVENV_LAUNCHER__", "LC_CTYPE"}
    check("허용 목록에 없는 환경변수가 없음", not extra and "보이면-안-됨" not in json.dumps(seen, ensure_ascii=False), str(extra))
    check("따로 떨어진 모드(-I), 작업 폴더에서 실행", seen["flags"] == [1, 1] and TEMP not in seen["path"]
          and os.path.samefile(seen["cwd"], folder))
    with open(os.path.join(folder, "input.json"), encoding="utf-8") as f:
        check("input.json 에 비밀값이 없음", "보이면-안-됨" not in f.read())

    # 진짜 자식을 끝까지 돌린 뒤 무엇이 import 됐는지 봅니다
    work = os.path.join(TEMP, "imports")
    shutil.copytree(folder, work, ignore=shutil.ignore_patterns("job.json*"))    # 상태 파일은 관리자가 아직 쓰는 중일 수 있음
    os.makedirs(os.path.join(work, "bars"), exist_ok=True)
    with open(os.path.join(work, "input.json"), encoding="utf-8") as f:
        raw = json.load(f)
    for item in raw["symbols"]:
        for bar, part in (("1d", item["daily"]), ("5m", item["bars"])):
            bars = market.table[(item["symbol"], bar)]
            np.savez(os.path.join(work, "bars", f"{part['n']}.npz"), **{k: getattr(bars, k) for k in KEYS})
    code = ("import runpy, sys\nsys.argv = sys.argv[1:]\n"
            "try:\n    runpy.run_path(sys.argv[0], run_name='__main__')\nexcept SystemExit as e:\n    assert not e.code\n"
            "print('\\n'.join(sys.modules))")
    before = set(os.listdir(work))
    run = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", code, job.WORKER, work], cwd=work, env=job.child_env(),
                         capture_output=True, text=True, encoding="utf-8")
    modules = set(run.stdout.split())
    banned = {"requests", "urllib3", "dotenv", "pandas", "flask", "discord", "config", "core.vwap", "http.client", "ssl",
              "core.trading.market_data", "core.trading.toss_client", "core.trading.lab.job"}
    check("계산이 끝남", run.returncode == 0 and "core.trading.lab.method_test" in modules, run.stderr[-500:])
    check("네트워크·설정 파일과 이어지는 코드를 import 하지 않음", not modules & banned, str(modules & banned))
    check("새로 쓴 파일은 out.json 과 progress.json 뿐", set(os.listdir(work)) - before <= {"out.json", "progress.json"})


def test_stop():
    """시간 초과, 취소, 동시에 하나"""
    beat = "while True:\n    open('beat.txt', 'a').write('x')\n    time.sleep(0.02)\n"

    def stopped(folder):
        path = os.path.join(folder, "beat.txt")
        size = os.path.getsize(path)
        time.sleep(0.4)
        return size > 0 and os.path.getsize(path) == size

    market, dates = small_market()
    period = (make_raw(**RAW), 10_000, dates[20], dates[-1])
    with Swapped(fake_worker(beat)):
        jobs = manager(market, compute_sec=1.0)
        job_id = jobs.start(*period)
        try:
            jobs.start(*period)
            busy = ""
        except job.Busy as e:
            busy = (e.job_id, str(e))
        check("도는 동안에는 하나 더 시작할 수 없음", busy and busy[0] == job_id and "계산하는 중" in busy[1])
        done, _ = wait_done(jobs, job_id)
        check("시간이 넘으면 실패로 끝내고 알림", done["state"] == "failed" and "초 안에 끝나지 않아" in done["message"], str(done))
        check("자식이 실제로 멈춤", stopped(os.path.join(jobs._folder, job_id)))

        jobs = manager(market)
        job_id = jobs.start(*period)
        path = os.path.join(jobs._folder, job_id, "beat.txt")
        until = time.monotonic() + 20
        while not os.path.exists(path) and time.monotonic() < until:
            time.sleep(0.02)
        check("계산 중 취소", jobs.cancel(job_id))
        done, _ = wait_done(jobs, job_id)
        check("취소됨으로 끝나고 자식이 멈춤", done["state"] == "canceled" and stopped(os.path.join(jobs._folder, job_id)))
        check("끝난 작업은 취소할 수 없음", not jobs.cancel(job_id) and not jobs.cancel("j_000000000000"))

    slow, dates = small_market(wait=5)
    jobs = manager(slow)
    job_id = jobs.start(*period)
    jobs.cancel(job_id)
    done, _ = wait_done(jobs, job_id, 4)
    check("내려받는 중 취소", done["state"] == "canceled" and len(slow.calls) <= 1, str(done))
    jobs = manager(slow, download_sec=0.2)
    done, _ = wait_done(jobs, jobs.start(*period), 4)
    check("내려받기 시간 제한", done["state"] == "failed" and "시세를 받는 데" in done["message"], str(done))
    slow.wait = 0
    done, _ = wait_done(jobs, jobs.start(*period))
    check("끝난 뒤에는 새 작업을 받음", done["state"] == "done", done["message"])

    # 부모가 정리하지 못해도 자식 스스로 시간 안에 끝납니다
    folder = os.path.join(TEMP, "alone")
    os.makedirs(folder)
    code = f"import sys, time; sys.path.insert(0, {PROJECT_ROOT!r}); from core.trading.lab import worker; worker._watch(0.5); time.sleep(30)"
    began = time.monotonic()
    run = subprocess.run([sys.executable, "-I", "-c", code], cwd=folder)
    check("자식의 자체 시간 제한", run.returncode == 3 and time.monotonic() - began < 15, str(run.returncode))


def test_restart_and_folders():
    """재시작 뒤 정리, 폴더는 최근 5개만"""
    market, dates = small_market()
    period = (make_raw(symbols=("AAA",)), 10_000, dates[25], dates[-1])
    jobs = manager(market)
    for number, state in enumerate(("downloading", "running", "done", "canceled")):
        folder = os.path.join(jobs._folder, f"j_00000000000{number}")
        os.makedirs(os.path.join(folder, "bars"))
        with open(os.path.join(folder, "job.json"), "w", encoding="utf-8") as f:
            json.dump({"job_id": os.path.basename(folder), "state": state, "pct": 10, "message": "", "created_at": number}, f)
    os.makedirs(os.path.join(jobs._folder, "j_0000000000ff"))        # 상태 파일이 없는 폴더
    os.makedirs(os.path.join(jobs._folder, "other"))
    check("남은 작업 2개를 실패로", jobs.recover() == 2 and jobs.recover() == 0)
    found = jobs.status("j_000000000001")
    check("다시 누르라는 안내", found["state"] == "failed" and "서버가 다시 켜져" in found["message"], str(found))
    check("끝난 작업의 결과 파일이 없으면 실패로 보여 줌", jobs.status("j_000000000002")["state"] == "failed")

    ids = [jobs.start(*period)]
    wait_done(jobs, ids[0])
    names = set(os.listdir(jobs._folder))
    check("새 작업까지 5개(오래된 것부터 지움)", names == {"other", ids[0], *(f"j_00000000000{n}" for n in range(4))}, str(names))
    for _ in range(5):
        ids.append(jobs.start(*period))
        wait_done(jobs, ids[-1])
    names = set(os.listdir(jobs._folder))
    check("다섯 번 더 하면 최근 5개만, 다른 폴더는 그대로", names == {"other", *ids[1:]}, str(names))
    check("지워진 작업은 모르는 번호", jobs.status(ids[0]) is None and jobs.status(ids[1])["state"] == "done")


def test_input():
    """입력 검사와 크기 상한"""
    market, dates = small_market()
    jobs = manager(market)
    good = make_raw(**RAW)
    for name, args, path in (
            ("설정", ({**good, "bar": "7m"}, 10_000, dates[20], dates[-1]), "bar"),
            ("시작 금액이 작음", (good, 99, dates[20], dates[-1]), "cash"),
            ("시작 금액이 글자", (good, "10000", dates[20], dates[-1]), "cash"),
            ("날짜 모양", (good, 10_000, "2026-1-5", dates[-1]), "start"),
            ("거꾸로 된 기간", (good, 10_000, dates[-1], dates[20]), "end"),
            ("아직 끝나지 않은 날", (good, 10_000, dates[20], "2999-01-04"), "end"),
            ("주말만", (good, 10_000, "2026-01-10", "2026-01-11"), "start")):
        paths, _ = errors_of(lambda: jobs.start(*args))
        check(f"거부: {name}", paths == [path], str(paths))
    check("거부한 뒤에는 폴더도 작업도 없음", not os.listdir(jobs._folder) and not market.calls)

    names = tuple("A" + chr(65 + n) for n in range(20))
    big = make_raw(symbols=names)
    paths, text = errors_of(lambda: jobs.start(big, 10_000, "2026-01-05", "2026-12-04"))
    days = int(text.split("까지를 ")[1].split("일")[0]) if paths else 0
    check("너무 크면 내려받기 전에 며칠로 줄일지 알림(20종목 5분봉은 38거래일)", paths == ["start"] and days == 52 and not market.calls, text)
    cfg = make_cfg(symbols=names)
    worst = max(job._weekdays(s, job.mt.shift(s, days - 1)) for s in ("2026-01-05", "2026-01-07", "2026-01-10"))
    check("알려 준 날수면 어느 요일에 시작해도 들어감", job._check_size(cfg, worst * 78 * 20, worst) is None)
    ok = make_cfg(symbols=names, on=("ma_trend",))
    check("20종목 일봉 10년은 됨", job._check_size(ok, job._weekdays("2016-01-04", "2025-12-31") * 20, 2600) is None)
    check("평일 세기", (job._weekdays("2026-01-05", "2026-01-11"), job._weekdays("2026-01-09", "2026-01-12")) == (5, 2))

    old = job.MAX_BARS
    try:                                                # 어림은 통과했지만 실제로 받은 봉이 더 많은 경우
        jobs._check = lambda raw, *_: make_cfg(**RAW)
        job.MAX_BARS = 500
        done, _ = wait_done(jobs, jobs.start(good, 10_000, dates[20], dates[-1]))
    finally:
        job.MAX_BARS = old
    check("받은 뒤 실제 봉 수로 한 번 더 확인", done["state"] == "failed" and "너무 많습니다" in done["message"], done["message"])


def test_download_problems():
    """받지 못한 시세"""
    period = (10_000, "2026-02-02", "2026-02-10")
    market, _ = small_market()
    del market.table[("BBB", "5m")]
    jobs = manager(market)
    done, _ = wait_done(jobs, jobs.start(make_raw(**RAW), *period))
    check("한 종목이라도 못 받으면 어느 종목인지 알리고 멈춤", done["state"] == "failed" and done["message"].startswith("BBB 시세를"),
          done["message"])
    market, _ = small_market()
    del market.table[("SPY", "1d")]
    jobs = manager(market)
    done, _ = wait_done(jobs, jobs.start(make_raw(**RAW, filters__market_trend__on=True), *period))
    check("지수도 마찬가지", done["message"].startswith("SPY 시세를") and "시장 방향 거르개" in done["message"], done["message"])
    market, _ = small_market()
    bars = market.table[("BBB", "5m")]
    market.table[("BBB", "5m")] = keep(bars, bars.day < day_number(period[1]))
    jobs = manager(market)
    done, _ = wait_done(jobs, jobs.start(make_raw(**RAW), *period))
    check("준비 봉만 있고 시험 기간의 봉이 없음", done["state"] == "failed" and "BBB: 그 기간의 시세가 없습니다" in done["message"],
          done["message"])
    market, _ = small_market(lose=1)
    jobs = manager(market)
    done, _ = wait_done(jobs, jobs.start(make_raw(**RAW), *period))
    check("받은 파일이 그새 지워졌으면 다시 받음", done["state"] == "done" and len(market.calls) == 5, done["message"])


def test_distrust_child():
    """자식의 결과는 확인하고 받음"""
    market, dates = small_market()
    period = (make_raw(symbols=("AAA",)), 10_000, dates[25], dates[-1])
    jobs = manager(market)
    good, _ = wait_done(jobs, jobs.start(*period))
    text = json.dumps({"ok": True, "result": good["result"]})
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = Keep()
    logging.getLogger("vwap_bot").addHandler(handler)
    write = "open('out.json', 'w', encoding='utf-8').write({})\n"
    bad = lambda **changes: json.dumps({"ok": True, "result": {**good["result"], **changes}})      # noqa: E731
    cases = {
        "그대로면 받음": (text, "done"),
        "모르는 칸": (bad(extra=1), "failed"),
        "칸이 다른 모양": (bad(trades={}), "failed"),
        "무한대": (bad().replace('"days_halted": 0', '"days_halted": 0, "x": 1e999'), "failed"),
        "거래가 너무 많음": (bad(trades=good["result"]["trades"][:1] * 501 or [{}] * 501), "failed"),
        "너무 긴 문장": (bad(headline="가" * 3_000), "failed"),
        "JSON 이 아님": ("{", "failed"),
    }
    for name, (body, want) in cases.items():
        with Swapped(fake_worker(write.format(repr(body)))):
            done, _ = wait_done(jobs, jobs.start(*period))
        check(name, done["state"] == want and (want == "done" or "계산하다 문제가 생겼습니다" in done["message"]), done["message"])
    with Swapped(fake_worker("open('out.json', 'w').write(' ' * (2 * 1024 * 1024 + 1))\n")):
        done, _ = wait_done(jobs, jobs.start(*period))
    check("2MB 를 넘는 결과", done["state"] == "failed")

    lines.clear()
    crash = "sys.stderr.write('E' * 5000)\n" + write.format(repr(json.dumps({"ok": False, "error": "ZeroDivisionError"}))) + "sys.exit(1)\n"
    with Swapped(fake_worker(crash)):
        done, _ = wait_done(jobs, jobs.start(*period))
    check("화면에는 오류 이름만", done["message"] == "계산하다 문제가 생겼습니다(ZeroDivisionError).", done["message"])
    check("자세한 내용은 앞 2,000자만 로그에", any(line.count("E") in range(1_990, 2_010) for line in lines))
    with Swapped(fake_worker(write.format(repr(json.dumps({"ok": False, "error": "<b>x</b>"}))) + "sys.exit(1)\n")):
        done, _ = wait_done(jobs, jobs.start(*period))
    check("이름 같지 않은 오류 이름은 옮기지 않음", "<b>" not in done["message"], done["message"])
    logging.getLogger("vwap_bot").removeHandler(handler)


if __name__ == "__main__":
    code = finish([
        test_hand, test_korean_close, test_same_as_engine, test_no_lookahead, test_money_adds_up, test_nothing_on, test_market_filter, test_notes,
        test_words_and_curve, test_whole_job, test_real_market_data, test_child_is_closed, test_stop,
        test_restart_and_folders, test_input, test_download_problems, test_distrust_child])
    shutil.rmtree(TEMP, ignore_errors=True)
    sys.exit(code)
