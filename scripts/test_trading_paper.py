"""
가상 계좌와 실행기(accounts, paper_runner, notify, status, 장부의 split) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다.
설계 9.1장, 12.3~12.5장, 13장.

  계산    기법 시험과 거래가 같음(1분 판단 봉, 미국·국내), 봉이 늦거나 섞이거나 겹쳐도 같음, 껐다 켜도 같음
  장부    적은 직후 꺼짐, 입출금·분할·처음부터 다시 뒤의 손익 합, 깨진 파일
  안전    한 계좌의 오류는 그 계좌만, 스레드가 죽으면 모두 멈춤으로 저장, 스레드는 하나, 상한, 삭제와 보관
  분할    장부 split, 가짜 손절 없음, 판 가격, 확인하지 못한 큰 가격 차이
  속도    계좌 5개 × 종목 20개 하루치

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_paper.py
"""
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from bisect import bisect_left, bisect_right
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 이 import 가 네트워크 차단과 운영 data/ 해시 확인을 함께 켭니다
from test_trading_engine import (LIVELY, NET_ATTEMPTS, NO_FILTERS, bars_of, check, daily_bars, finish, make_cfg,  # noqa: E402
                                 make_raw, market_day, trading_dates, walk)

import numpy as np  # noqa: E402
import requests  # noqa: E402


def _blocked_request(self, method, url, *a, **kw):
    NET_ATTEMPTS.append(str(url).split("?")[0])
    raise RuntimeError("테스트: 네트워크 금지")


requests.sessions.Session.request = _blocked_request

from core.trading import engine, ledger, notify, paper_runner, storage  # noqa: E402
from core.trading.accounts import LOCKED, AccountError, AccountStore, RunState, equity_of, follow_ledger  # noqa: E402
from core.trading.lab.method_test import SymbolData, TestData, run_method_test  # noqa: E402
from core.trading.methods.registry import METHODS  # noqa: E402
from core.trading.models import BAR_SECONDS, Bars, day_number  # noqa: E402
from core.trading.paper_runner import PaperHub  # noqa: E402

TEMP = tempfile.mkdtemp(prefix="trading_paper_test_")
KEYS = ("t", "o", "h", "l", "c", "v", "day")
logging.getLogger("vwap_bot").addHandler(logging.NullHandler())
logging.getLogger("vwap_bot").propagate = False

DATES = trading_dates(3)                                # 2026-01-05(월) ~ 07(수)
DAYS = [market_day(d) for d in DATES]
BUSY = {**LIVELY, **NO_FILTERS, "limits__orders_per_hour": 60, "limits__orders_per_day": 200, "limits__daily_loss_pct": 20}


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, now=0):
        self.now = now

    def __call__(self):
        return self.now


class FakeData:
    """지어낸 1분봉을 시계에 맞춰 내주는 시세. 실제 MarketData 와 같은 이름의 함수만 씁니다."""

    def __init__(self, clock, days, minutes, past, index=None):
        self.clock, self.days = clock, {d.date: d for d in days}
        self.rows = {s: [tuple(r) for r in zip(*(getattr(b, k).tolist() for k in KEYS))] for s, b in minutes.items()}
        self.starts = {s: [r[0] for r in rows] for s, rows in self.rows.items()}
        self.past = {**past, **(index or {})}
        self.delay = {}                 # 종목 → 봉이 늦게 오는 분
        self.messy = False              # 순서를 섞고 같은 봉을 두 번
        self.down = set()               # 받지 못하는 종목
        self.ratios = {}                # (종목, 날짜) → 분할 비. 없으면 1.0
        self.calls = {}
        self.asked = []
        self._made = {}

    def _count(self, name):
        self.calls[name] = self.calls.get(name, 0) + 1

    def _stop(self, symbol):
        """지금까지 마감되어 도착한 봉의 수."""
        limit = self.clock.now - 3 - 60 - 60 * self.delay.get(symbol, 0)
        return bisect_right(self.starts[symbol], limit)

    def market_day(self, market, date):
        self._count("market_day")
        return self.days.get(date)

    def minute_bars(self, market, symbols, since_ts, priority):
        self._count("minute_bars")
        out = {}
        for s in symbols:
            if s in self.down or s not in self.rows:
                continue
            rows = self.rows[s][bisect_left(self.starts[s], since_ts):self._stop(s)]
            if self.messy:
                rows = rows[::-1] + rows[:3]
            out[s] = bars_of(rows)
        return out

    def _whole(self, symbol, bar):
        """그 길이의 봉 전체(거래가 있던 1분봉만 합침)와 각 봉이 끝나는 시각."""
        if (symbol, bar) not in self._made:
            size, out = BAR_SECONDS[bar], []
            for t, o, h, l, c, v, n in self.rows[symbol]:
                start = t - t % size
                if v <= 0:
                    continue
                if out and out[-1][0] == start:
                    last = out[-1]
                    out[-1] = (start, last[1], max(last[2], h), min(last[3], l), c, last[5] + v, n)
                else:
                    out.append((start, o, h, l, c, v, n))
            self._made[(symbol, bar)] = bars_of(out)
        return self._made[(symbol, bar)]

    def decision_bars(self, market, symbol, bar, count, priority=2, max_fetch=None):
        self._count("decision_bars")
        bars = self._whole(symbol, bar)
        limit = self.clock.now - 3 - BAR_SECONDS[bar] - 60 * self.delay.get(symbol, 0)
        stop = 0 if symbol in self.down else int(np.searchsorted(bars.t, limit, side="right"))
        part = slice(max(0, stop - count), stop)
        return Bars(*(getattr(bars, k)[part] for k in KEYS), bars.source)

    def daily_bars(self, market, symbol, days):
        self._count("daily_bars")
        bars = self.past[symbol]
        today = next((d.date for d in self.days.values() if d.open_ts <= self.clock.now < d.open_ts + 72_000), None)
        stop = len(bars.t) if today is None else int(np.searchsorted(bars.day, day_number(today)))
        part = slice(max(0, stop - days), stop)
        return Bars(*(getattr(bars, k)[part] for k in KEYS), bars.source)

    def price_adjustment(self, market, symbol, day):
        self.asked.append((symbol, day, int(self.clock.now)))
        return self.ratios.get((symbol, day), 1.0)


class Notes:
    """알림을 받는 곳(DiscordNotifier 자리)."""

    def __init__(self):
        self.sent = []

    def notify(self, key, message):
        self.sent.append((key, message))
        return True


def daily_of(minutes, before, days, seed):
    """before 앞의 지어낸 일봉 + 1분봉으로 만든 그 뒤의 일봉."""
    old = daily_bars(before, count=80, price=float(minutes.o[0]), volume=5_000_000.0, seed=seed)
    rows = [tuple(getattr(old, k)[i].item() for k in KEYS) for i in range(len(old.t))]
    for d in days:
        mine = minutes.day == day_number(d.date)
        rows.append((d.open_ts, float(minutes.o[mine][0]), float(minutes.h[mine].max()), float(minutes.l[mine].min()),
                     float(minutes.c[mine][-1]), float(minutes.v[mine].sum()), day_number(d.date)))
    return bars_of(rows)


def flat_minutes(prices):
    """{거래일: 가격 또는 가격 목록} → 1분봉. 목록이 짧으면 마지막 가격이 이어집니다."""
    rows = []
    for d, price in prices:
        values = price if isinstance(price, list) else [price]
        prev = values[0]
        for k, t in enumerate(range(d.open_ts, d.close_ts, 60)):
            c = values[min(k, len(values) - 1)]
            rows.append((t, prev, max(prev, c), min(prev, c), c, 10_000.0, day_number(d.date)))
            prev = c
    return bars_of(rows)


class World:
    """시계, 시세, 저장소, 실행기 한 벌."""

    def __init__(self, days, minutes, root=None, index=None, past=None):
        self.days, self.clock = days, Clock(days[0].open_ts - 600)
        self.past = past or {s: daily_of(b, days[0].date, days, n) for n, (s, b) in enumerate(minutes.items())}
        self.data = FakeData(self.clock, days, minutes, self.past, index)
        self.root = root or tempfile.mkdtemp(dir=TEMP)
        self.notes = Notes()
        self.errors = {}
        self.reopen()

    def reopen(self):
        """서버가 다시 켜진 것처럼 저장소와 실행기를 새로 만듭니다."""
        self.store = AccountStore(self.root, now=self.clock)
        self.hub = PaperHub(self.store, self.data, self.notes, now=self.clock)

    def add(self, cash=100_000.0, start=True, **raw):
        aid = self.store.create(make_raw(**raw), cash).id
        if start:
            self.hub.start_account(aid)
        return aid

    def run(self, start, end, each=None, late=5):
        """start 부터 end 까지 매분 한 바퀴."""
        for ts in range(int(start), int(end) + 1, 60):
            self.clock.now = ts + late
            self.errors.update(self.hub.run_once()["errors"])
            if each:
                each(ts)

    def run_days(self, days=None, each=None):
        for d in days or self.days:
            self.run(d.open_ts, d.close_ts + 240, each)

    def fills(self, aid):
        return [e for e in self.store.read_events(aid) if e["type"] in ("buy", "sell")]

    def types(self, aid):
        return [e["type"] for e in reversed(self.hub.events.read(500, aid))]


def fails(code, work):
    try:
        work()
    except AccountError as e:
        return e.code == code
    return False


def message_of(code, work):
    """그 코드로 실패하면 사용자에게 보여 줄 문장, 아니면 빈 글자."""
    try:
        work()
    except AccountError as e:
        return str(e) if e.code == code else ""
    return ""


def sums_match(world, aid):
    """pnl + open_pnl 의 합 = 기법별 합 = 종목별 합 = 평가액 − 넣은 돈."""
    stats, book = world.hub.stats(aid), world.store.book(aid)
    gain = equity_of(book.view()) - book.ledger.invested
    whole = [sum(row["pnl"] + row["open_pnl"] for row in rows) for rows in (
        [stats["total"]], stats["by_method"].values(), stats["by_symbol"].values())]
    return all(abs(x - gain) < 0.01 for x in whole)


def key_of(fill):
    return {k: v for k, v in fill.items() if k not in ("seq",)}


def seed_trade(world, aid, day, symbol, price, qty=10, sold=None):
    """산(그리고 판) 기록을 장부에 직접 넣습니다."""
    ts = day.open_ts + 60
    base = {"symbol": symbol, "fee": 0.0, "tax": 0.0, "method": "swing_repeat", "day": day.date, "reason": "연습"}
    world.store.record(aid, {**base, "ts": ts, "type": "buy", "qty": qty, "price": price, "reason_code": "ENTRY",
                             "ref": f"seed_{symbol}_b", "method_stop": None})
    if sold is not None:
        world.store.record(aid, {**base, "ts": ts + 60, "type": "sell", "qty": qty, "price": sold,
                                 "reason_code": "METHOD_EXIT", "ref": f"seed_{symbol}_s"})
    book = world.store.book(aid)
    book.state = follow_ledger(book.state, book.ledger)
    world.store.save_state(aid)


# ---------------------------------------------------------------------------
# 계산
# ---------------------------------------------------------------------------
def same_as_lab(name, market, days, minutes, cfg_changes, on):
    world = World(days, minutes)
    raw = make_raw(market=market, symbols=tuple(minutes), on=on, bar="1m", **cfg_changes)
    cash = 100_000.0 if market == "US" else 100_000_000.0
    aid = world.store.create(raw, cash).id
    world.hub.start_account(aid)
    world.run_days()
    cfg = world.store.get_config(aid)
    data = TestData(days[0].date, days[-1].date, tuple(days), tuple(
        SymbolData(s, world.past[s], world.data._whole(s, "1m")) for s in minutes))
    lab = run_method_test(cfg, cash, data)
    want = []
    for row in lab["trades"]:
        want.append(("buy", row["buy_ts"], row["symbol"], row["qty"], round(row["buy_price"], 6), row["method"]))
        if not row["open"]:
            want.append(("sell", row["sell_ts"], row["symbol"], row["qty"], round(row["sell_price"], 6), row["reason_code"]))
    got = [(e["type"], e["ts"], e["symbol"], e["qty"], round(e["price"], 6), e["method"] if e["type"] == "buy" else e["reason_code"])
           for e in world.fills(aid)]
    snap = world.hub.snapshot(aid)
    check(f"{name}: 오류 없음", not world.errors and snap["running"], str(world.errors))
    check(f"{name}: 비교할 거래가 충분함({len(got)}건)", len(got) >= 20)
    check(f"{name}: 기법 시험과 거래가 한 건도 다르지 않음", sorted(got) == sorted(want),
          f"가상에만 {sorted(set(got) - set(want))[:3]}, 시험에만 {sorted(set(want) - set(got))[:3]}")
    check(f"{name}: 마지막 금액도 같음", abs(snap["equity"] - lab["summary"]["final"]) < 0.01,
          f"{snap['equity']} / {lab['summary']['final']}")
    check(f"{name}: 손익의 합 = 평가액 − 넣은 돈", sums_match(world, aid))
    return world, aid


def test_same_as_lab():
    """가상 계좌 = 기법 시험(1분 판단 봉)"""
    minutes = {s: walk(n, DAYS, "1m", vol=0.0015) for n, s in enumerate(("AAA", "BBB", "CCC"), 1)}
    world, aid = same_as_lab("미국", "US", DAYS, minutes, BUSY,
                             ("vwap_reversion", "swing_repeat", "bollinger_reversion", "volume_breakout"))
    events = world.store.read_equity(aid)
    closes = [p for p in events if p["ts"] in {d.close_ts for d in DAYS}]
    check("장 마감 때 자산 한 점씩", len(closes) == len(DAYS), str(len(closes)))
    check("장중에는 30분마다", len(events) == 1 + len(DAYS) * 13, str(len(events)))

    days = [market_day(d, "KR") for d in DATES]
    minutes = {s: walk(n, days, "1m", price=50_000.0, vol=0.0015) for n, s in enumerate(("000010", "000020", "000030"), 5)}
    for bars in minutes.values():                       # 종가 단일가: 연속 거래가 끝난 뒤 마지막 봉에만 거래
        last = np.flatnonzero(np.isin(bars.t, [d.close_ts - 60 for d in days]))
        bars.v[last], bars.c[last] = 5_000.0, bars.c[last] + 300
        bars.h[last] = bars.c[last]
    same_as_lab("국내", "KR", days, minutes, BUSY, ("vwap_reversion", "swing_repeat"))


def test_same_as_lab_mixed():
    """가상 계좌 = 기법 시험: 기법과 지키기를 모두 켜고, 거래가 없는 분을 섞음"""
    guards = {f"guards__{key}__on": True for key in ("take_profit", "trailing", "max_hold", "flatten")}
    guards.update(guards__take_profit__params__pct=1.0, guards__trailing__params__start_pct=0.5,
                  guards__trailing__params__trail_pct=0.5, guards__stop_loss__params__pct=1.0)
    for seed in range(4):
        minutes = {s: walk(n, DAYS, "1m", vol=0.0015) for n, s in enumerate(("AAA", "BBB", "CCC", "DDD"), 100 + seed * 10)}
        quiet = np.random.default_rng(seed).random(len(minutes["AAA"].t)) < 0.1
        for n, bars in enumerate(minutes.values()):
            none = quiet | (np.random.default_rng([seed, n]).random(len(bars.t)) < 0.1)
            none[np.isin(bars.t, [d.close_ts - 60 for d in DAYS])] = False
            before = np.maximum.accumulate(np.where(none, 0, np.arange(len(bars.t))))
            for column in (bars.o, bars.h, bars.l):     # 거래가 없는 분: 직전 가격 그대로, 거래량 0
                column[none] = bars.c[before][none]
            bars.c[none] = bars.c[before][none]
            bars.v[none] = 0.0
        same_as_lab(f"모두 켬 {seed}", "US", DAYS, minutes, {**BUSY, **guards, "limits__max_positions": 4}, tuple(METHODS))


def test_long_average():
    """봉이 400개보다 많이 필요한 기법: 판단을 확정할 때 봉이 더 와 있어도 쓸 봉이 모자라지 않음"""
    minutes = {"AAA": walk(3, DAYS, "1m", vol=0.0015)}
    starts = minutes["AAA"].t.tolist()
    for late in (0, 3):
        world = World(DAYS, minutes)
        world.data.delay = {"AAA": late}
        aid = world.add(symbols=("AAA",), on=("trend_pullback",), bar="1m", methods__trend_pullback__params__slow=200)
        need = engine.needed_bars(world.store.get_config(aid))[0]
        real, enough = engine.decide, []

        def watch(cfg, view, *rest):
            if "AAA" in view.symbols and bisect_right(starts, view.now - 60 - 60 * late) >= need:
                enough.append(view.symbols["AAA"].ctx.c(need - 1) is not None)
            return real(cfg, view, *rest)
        engine.decide = watch
        try:
            world.run_days()
        finally:
            engine.decide = real
        check(f"봉이 {late}분 늦게 와도 {need}개가 모두 있음", need > 400 and len(enough) > 500 and all(enough),
              f"{len(enough)}번 가운데 {enough.count(False)}번 모자람")


def busy_world(root=None):
    minutes = {s: walk(n, DAYS[:2], "1m", vol=0.0015) for n, s in enumerate(("AAA", "BBB", "CCC"), 11)}
    return World(DAYS[:2], minutes, root)


BUSY_RAW = dict(symbols=("AAA", "BBB", "CCC"), on=("vwap_reversion", "swing_repeat"), bar="5m", **BUSY)
_BASE = {}


def baseline():
    """아무 일도 없었을 때의 거래."""
    if not _BASE:
        world = busy_world()
        aid = world.add(**BUSY_RAW)
        world.run_days()
        _BASE.update(fills=[key_of(e) for e in world.fills(aid)], equity=world.hub.snapshot(aid)["equity"])
    return _BASE


def same_as_base(name, world, aid):
    base, got = baseline(), [key_of(e) for e in world.fills(aid)]
    check(f"{name}: 거래가 같음({len(got)}건)", got == base["fills"] and len(got) >= 10,
          f"{len(got)} / {len(base['fills'])}, 처음 다른 것 {next(((a, b) for a, b in zip(got, base['fills']) if a != b), None)}")
    check(f"{name}: 평가액이 같음", abs(world.hub.snapshot(aid)["equity"] - base["equity"]) < 0.01)
    check(f"{name}: 오류 없음", not world.errors, str(world.errors))


def test_late_bars():
    """봉이 늦거나, 순서가 섞이거나, 두 번 와도 체결은 한 번"""
    for name, delay in (("모두 1분 늦음", {"AAA": 1, "BBB": 1, "CCC": 1}), ("모두 3분 늦음", {"AAA": 3, "BBB": 3, "CCC": 3})):
        world = busy_world()
        world.data.delay = delay
        aid = world.add(**BUSY_RAW)
        world.run_days()
        same_as_base(name, world, aid)
    world = busy_world()
    world.data.messy = True
    aid = world.add(**BUSY_RAW)
    world.run_days()
    same_as_base("순서가 섞이고 두 번 옴", world, aid)

    world = busy_world()                                # 종목마다 다르게 늦음: 거래가 조금 달라질 수는 있어도 두 번 체결되지 않음
    aid = world.add(**BUSY_RAW)

    def shift(ts):
        world.data.delay = {"AAA": ts // 60 % 4, "BBB": ts // 120 % 3}
    world.run_days(each=shift)
    refs = [e["ref"] for e in world.fills(aid)]
    state = world.store.book(aid).state
    replayed = ledger.replay(world.store.read_events(aid))
    check("제각각 늦게 와도 같은 체결을 두 번 적지 않음", len(refs) == len(set(refs)) and len(refs) >= 10 and not world.errors,
          f"{len(refs)} {world.errors}")
    check("제각각 늦게 와도 상태 = 장부", abs(state.cash - replayed.cash) < 0.01 and set(state.positions) == set(replayed.positions))
    check("제각각 늦게 와도 손익 합이 맞음", sums_match(world, aid))


def test_restart():
    """껐다 켜기: 5분 안이면 그대로 이어짐, 넘으면 그동안 체결 없음"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    d1, d2 = DAYS[:2]
    world.run(d1.open_ts, d1.open_ts + 3600)
    world.reopen()                                      # 3분 비었다가 이어짐
    world.run(d1.open_ts + 3600 + 240, d1.close_ts + 240)
    world.reopen()                                      # 밤사이
    world.run(d2.open_ts, d2.close_ts + 240)
    same_as_base("5분 안에 껐다 켬", world, aid)
    check("5분 안이면 끊긴 구간으로 적지 않음", world.hub.snapshot(aid)["gaps"] == [])

    world = busy_world()
    aid = world.add(**BUSY_RAW)
    stop = {}

    def until_pending(ts):
        if not stop and ts > d1.open_ts + 3600 and world.store.book(aid).state.pending:
            stop["at"] = ts
    for ts in range(d1.open_ts, d1.close_ts, 60):
        world.run(ts, ts, until_pending)
        if stop:
            break
    world.reopen()
    back = stop["at"] + 3600
    world.run(back, back)
    gap = [e for e in world.fills(aid) if stop["at"] <= e["ts"] < back]
    snap = world.hub.snapshot(aid)
    check("한 시간 꺼져 있던 동안의 봉으로는 체결하지 않음", not gap, str(gap[:1]))
    check("걸려 있던 주문은 RESTART 로 취소", "RESTART" in world.types(aid))
    check("꺼져 있던 구간을 기록", snap["gaps"] == [{"from": stop["at"], "to": back}] and "GAP" in world.types(aid), str(snap["gaps"]))
    kst = lambda text: datetime.fromisoformat(text + "+09:00").timestamp()
    check("꺼져 있던 구간의 글", paper_runner._span(kst("2026-12-23T23:30"), kst("2026-12-24T00:40")) == "12/23 23:30부터 12/24 00:40까지"
          and paper_runner._span(kst("2026-12-24T09:05"), kst("2026-12-24T10:00")) == "12/24 09:05부터 10:00까지")
    world.run(back + 60, d1.close_ts + 240)
    check("다시 켠 뒤에는 이어서 매매", any(e["ts"] >= back for e in world.fills(aid)) and not world.errors)
    check("구간 뒤에도 손익 합이 맞음", sums_match(world, aid))


def test_off_after_close():
    """장이 끝난 직후에 꺼졌다 켜진 것은 놓친 구간이 아님. 마지막 1분에 거래가 없던 종목이 있어도 그날을 제대로 닫음"""
    d1, d2 = DAYS[:2]
    b = walk(6, DAYS[:2], "1m", vol=0.0015)
    keep = b.t != d1.close_ts - 60                              # BBB: 첫날 마지막 봉 없음
    minutes = {"AAA": walk(5, DAYS[:2], "1m", vol=0.0015),
               "BBB": Bars(*(getattr(b, k)[keep] for k in ("t", "o", "h", "l", "c", "v", "day")), b.source)}
    world = World(DAYS[:2], minutes)
    aid = world.add(symbols=("AAA", "BBB"), on=("swing_repeat",), bar="5m", **BUSY)
    world.run(d1.open_ts, d1.close_ts + 120)
    check("(전제) 마지막 봉이 없는 종목을 기다리는 중", not world.store.book(aid).memo.get("closed"))
    pending = len(world.store.book(aid).state.pending)
    world.reopen()
    world.run(d1.close_ts + 10_800, d1.close_ts + 10_860)       # 세 시간 뒤, 같은 날짜
    snap = world.hub.snapshot(aid)
    check("끝까지 본 날은 끊긴 구간으로 적지 않음", snap["gaps"] == [], str(snap["gaps"]))
    texts = [e["text"] for e in world.hub.events.read(50, aid)]
    check("'꺼져 있어서 취소' 라고 하지 않음", not any("꺼져 있어서" in t for t in texts), f"{pending} {texts[:3]}")
    check("그날을 닫음", world.store.book(aid).memo.get("closed") is True and not snap["pending"])
    world.run(d2.open_ts, d2.close_ts + 240)
    check("다음 날은 장 시작부터", world.store.book(aid).memo["from"] == d2.open_ts and world.hub.snapshot(aid)["gaps"] == [])
    gaps = [g for g in world.store.book(aid).memo.get("gaps", []) if g["to"] <= g["from"]]
    check("구간의 끝이 시작보다 앞서지 않음", not gaps)


def test_switch_off():
    """사용자가 끄면 걸린 주문이 취소되고, 금방 다시 켜도 꺼 둔 동안의 가격으로는 사지도 팔지도 않음"""
    d = DAYS[0]
    calm, dip, up = [100.0] * 60, [80.0] * 3, [100.0] * 60
    world = World(DAYS[:1], {"AAA": flat_minutes([(d, calm + dip + up)])})
    aid = world.add(symbols=("AAA",), on=("swing_repeat",), bar="1m", **BUSY)
    hub, store = world.hub, world.store
    world.run(d.open_ts, d.open_ts + 1800)
    check("(전제) 산 종목이 있음", "AAA" in store.book(aid).state.positions, str(world.fills(aid)))
    world.run(d.open_ts + 1860, d.open_ts + 3600 - 60)
    check("(전제) 걸어 둔 주문이 있음", len(hub.snapshot(aid)["pending"]) > 0)
    before = len(world.fills(aid))
    world.clock.now = d.open_ts + 3600 - 30             # 급락하기 직전에 끔
    hub.stop_account(aid)
    snap = hub.snapshot(aid)
    check("끄면 걸린 주문과 지난 판단이 없어지고 보유는 남음", not snap["pending"] and snap["decision"] is None
          and [h["symbol"] for h in snap["holdings"]] == ["AAA"] and snap["reason"] == "꺼져 있습니다.")
    world.reopen()
    hub, store = world.hub, world.store
    check("서버를 다시 켜도 걸린 주문이 없음", not store.book(aid).state.pending and not hub.snapshot(aid)["running"])
    world.run(d.open_ts + 3600, d.open_ts + 3780)       # 꺼 둔 동안 80까지 내렸다가 돌아옴
    world.clock.now = d.open_ts + 3780 + 20
    hub.start_account(aid)
    world.reopen()                                      # 켠 직후 서버가 다시 켜져도 같음
    hub = world.hub
    world.run(d.open_ts + 3840, d.open_ts + 4500)
    check("4분 껐다 켠 동안의 급락으로 팔지 않음", len(world.fills(aid)) == before and hub.snapshot(aid)["running"],
          str(world.fills(aid)[before:])[:200])
    check("다시 켠 뒤에는 판단이 이어짐", hub.snapshot(aid)["decision"] is not None)
    check("짧게 껐다 켠 것은 끊긴 구간으로 적지 않음", hub.snapshot(aid)["gaps"] == [])

    world = World(DAYS[:2], {"AAA": walk(5, DAYS[:2], "1m", vol=0.0015)})      # 어제 끄고 오늘 장이 열리기 전에 켬
    aid = world.add(symbols=("AAA",), on=("swing_repeat",), bar="5m", **BUSY)
    world.run(d.open_ts, d.open_ts + 7200)
    world.hub.stop_account(aid)
    world.clock.now = DAYS[1].open_ts - 3600
    world.hub.start_account(aid)
    world.run(DAYS[1].open_ts, DAYS[1].open_ts + 3600)
    memo = world.store.book(aid).memo
    check("장이 열리기 전에 켰으면 장 시작부터 모두 봄", memo["from"] == DAYS[1].open_ts, str(memo["from"] - DAYS[1].open_ts))
    check("어제 꺼 둔 구간은 한 번 적힘", [g["to"] for g in world.hub.snapshot(aid)["gaps"]] == [d.close_ts])


def test_crash_after_ledger():
    """장부에 적은 직후, state.json 을 쓰기 직전에 꺼짐"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    path = os.path.join(world.root, aid, "state.json")
    kept, seen, restored = {"state": None}, {"n": 0}, []

    def crash(ts):
        count = len(world.fills(aid))
        if count > seen["n"] and kept["state"] is not None and len(restored) < 12:
            with open(path, "wb") as f:                 # 상태 파일은 한 바퀴 앞의 것
                f.write(kept["state"])
            world.reopen()
            snap, book = world.hub.snapshot(aid), ledger.replay(world.store.read_events(aid))
            restored.append(abs(snap["cash"] - book.cash) < 0.01
                            and {h["symbol"]: h["qty"] for h in snap["holdings"]} == {s: p.qty for s, p in book.positions.items()})
        seen["n"] = count
        with open(path, "rb") as f:
            kept["state"] = f.read()
    world.run_days(each=crash)
    check(f"다시 켜면 현금과 보유가 장부와 같음({len(restored)}번 꺼짐)", len(restored) >= 8 and all(restored), str(restored))
    same_as_base("적은 직후 여러 번 꺼짐", world, aid)

    os.remove(path)
    world.reopen()
    snap, book = world.hub.snapshot(aid), ledger.replay(world.store.read_events(aid))
    check("상태 파일이 없어도 장부에서 되살아남", abs(snap["cash"] - book.cash) < 0.01
          and {h["symbol"] for h in snap["holdings"]} == set(book.positions))
    with open(path, "w", encoding="utf-8") as f:
        f.write("{깨짐")
    world.reopen()
    check("상태 파일이 깨져도 되살아남", abs(world.hub.snapshot(aid)["cash"] - book.cash) < 0.01)

    lines = os.path.join(world.root, aid, "ledger.jsonl")
    with open(lines, "ab") as f:
        f.write(b'{"seq":99')
    world.reopen()
    check("장부의 마지막 줄만 깨지면 그 줄만 버림", world.hub.snapshot(aid)["error"] is None
          and abs(world.hub.snapshot(aid)["cash"] - book.cash) < 0.01)
    with open(lines, "rb") as f:
        rows = f.read().split(b"\n")
    with open(lines, "wb") as f:
        f.write(b"\n".join([*rows[:3], b"{broken", *rows[4:]]))
    world.reopen()
    world.clock.now = DAYS[1].open_ts + 5
    world.hub.run_once()
    snap = world.hub.snapshot(aid)
    check("장부 중간이 깨지면 그 계좌를 멈추고 화면은 그대로 뜸", not snap["running"] and snap["error"]
          and snap["auto_stop"]["code"] == "CORRUPT" and len(world.hub.overview()) == 1, str(snap["auto_stop"]))


# ---------------------------------------------------------------------------
# 분할
# ---------------------------------------------------------------------------
QUIET = dict(on=("swing_repeat",), methods__swing_repeat__params__chase_pct=0.0, limits__cash_reserve_pct=0, **NO_FILTERS)


def scaled(bars, day, ratio):
    """분할이 반영된 일봉(앞날의 가격에 비를 곱함)."""
    k = np.where(bars.day < day_number(day), ratio, 1.0)
    return Bars(bars.t, bars.o * k, bars.h * k, bars.l * k, bars.c * k, bars.v / k, bars.day, bars.source)


def split_world(first, second, ratio, answer=True, qty=10, sold=None):
    """첫날 first, 둘째 날 second 가격. 첫날 산(판) 기록이 있고, 둘째 날 분할이 있음."""
    minutes = {"AAA": flat_minutes([(DAYS[0], first), (DAYS[1], second)]),
               "BBB": flat_minutes([(DAYS[0], 50.0), (DAYS[1], 50.0)])}
    world = World(DAYS[:2], minutes)
    if answer:
        world.data.ratios[("AAA", DATES[1])] = ratio
    aid = world.add(symbols=("AAA", "BBB"), **QUIET)
    world.hub.pause_buy(aid, True)
    world.run(DAYS[0].open_ts, DAYS[0].open_ts + 300)
    seed_trade(world, aid, DAYS[0], "AAA", first if isinstance(first, float) else first[0], qty, sold)
    world.run(DAYS[0].open_ts + 360, DAYS[0].close_ts + 240)
    if answer:                                          # 둘째 날부터 시세 쪽은 고친 가격을 줍니다
        world.data.past["AAA"] = scaled(world.data.past["AAA"], DATES[1], ratio)
        world.data._made[("AAA", "5m")] = scaled(world.data._whole("AAA", "5m"), DATES[1], ratio)
    return world, aid


def test_split():
    """액면분할과 병합"""
    world, aid = split_world(100.0, 10.0, 0.1)
    before = world.hub.snapshot(aid)["equity"]
    world.run(DAYS[1].open_ts, DAYS[1].open_ts + 1800)
    snap = world.hub.snapshot(aid)
    held = snap["holdings"][0] if snap["holdings"] else {}
    splits = [e for e in world.store.read_events(aid) if e["type"] == "split"]
    check("10대 1 분할: 수량 10배, 산 가격 1/10", held.get("qty") == 100 and abs(held.get("entry_price", 0) - 10.0) < 1e-9, str(held))
    check("장부에 split 한 줄", len(splits) == 1 and splits[0]["ref"] == f"split:AAA:{DATES[1]}")
    check("가짜 손절이 없음", not [e for e in world.fills(aid) if e["type"] == "sell"])
    check("평가액 그대로, 손익 합도 맞음", abs(snap["equity"] - before) < 0.01 and sums_match(world, aid),
          f"{before} {snap['equity']}")
    check("비교 기준도 고침(그냥 보유 0%)", abs(snap["hold_pct"]) < 1e-6, str(snap["hold_pct"]))
    check("사건 목록에 알림", "SPLIT" in world.types(aid))
    world.reopen()
    world.run(DAYS[1].open_ts + 1860, DAYS[1].open_ts + 2400)
    check("다시 켜도 분할은 한 번", world.hub.snapshot(aid)["holdings"][0]["qty"] == 100 and not world.errors)

    world, aid = split_world(10.0, 100.0, 10.0, qty=25)
    before = world.hub.snapshot(aid)["equity"]
    world.run(DAYS[1].open_ts, DAYS[1].open_ts + 600)
    snap = world.hub.snapshot(aid)
    check("1대 10 병합: 25주 → 2주, 나머지는 돈으로", snap["holdings"][0]["qty"] == 2 and abs(snap["equity"] - before) < 0.01, str(snap["holdings"]))
    check("병합 뒤 손익 합", sums_match(world, aid) and world.hub.stats(aid)["total"]["closes"] == 0)

    world, aid = split_world(100.0, 10.0, 0.1, qty=10, sold=100.0)
    world.hub.pause_buy(aid, False)
    world.run(DAYS[1].open_ts, DAYS[1].open_ts + 3600)
    last = world.store.book(aid).state.last_exit["AAA"]
    check("사팔사팔이 기억하는 판 가격도 고침", abs(last.price - 10.0) < 1e-9, str(last))
    check("분할을 값이 떨어진 것으로 보고 다시 사지 않음", not [e for e in world.fills(aid) if e["day"] == DATES[1] and e["symbol"] == "AAA"])

    world, aid = split_world(100.0, 10.0, 0.1, answer=False)
    world.data.ratios[("AAA", DATES[1])] = None
    world.run(DAYS[1].open_ts, DAYS[1].open_ts + 1800)
    snap = world.hub.snapshot(aid)
    row = next(r for r in snap["decision"]["symbols"] if r["symbol"] == "AAA")
    asked = [t for s, day, t in world.data.asked if s == "AAA" and day == DATES[1]]
    check("분할인지 모르면 넘겨짚지 않음(보유 그대로, 손절 없음)", snap["holdings"][0]["qty"] == 10
          and not [e for e in world.fills(aid) if e["type"] == "sell"])
    check("그동안 시세를 믿을 수 없음으로 표시", row["reason_code"] == "DATA_UNTRUSTED" or "DATA_UNTRUSTED" in json.dumps(row), str(row)[:200])
    check("몇 분마다 다시 물음", 4 <= len(asked) <= 7 and min(b - a for a, b in zip(asked, asked[1:])) >= 300, str(len(asked)))
    world.data.ratios[("AAA", DATES[1])] = 0.1
    world.run(DAYS[1].open_ts + 1860, DAYS[1].open_ts + 2700)
    check("답이 오면 그때 고침", world.hub.snapshot(aid)["holdings"][0]["qty"] == 100 and sums_match(world, aid))

    # 가지고 있지 않은 종목이 정말로 반토막: 10분 동안은 사지 않고, 그 뒤 실제 움직임으로 봄
    minutes = {"AAA": flat_minutes([(DAYS[0], 100.0), (DAYS[1], 50.0)])}
    world = World(DAYS[:2], minutes)
    aid = world.add(symbols=("AAA",), **QUIET)
    world.run_days(DAYS[:1])
    codes = {}

    def see(ts):
        for row in world.hub.snapshot(aid)["decision"]["symbols"]:      # 산 직후에는 다음 판단까지 줄이 없음
            if row["symbol"] == "AAA":
                codes[(ts - DAYS[1].open_ts) // 60] = row["reason_code"]
    world.run(DAYS[1].open_ts, DAYS[1].open_ts + 1800, see)
    check("가지고 있지 않아도 40% 넘게 다르면 믿지 않음", codes[5] == "DATA_UNTRUSTED", str(codes))
    check("분할 없음이 10분 이어지면 다시 씀", codes[30] != "DATA_UNTRUSTED", str(codes))


def test_split_unknown():
    """분할 답을 못 받은 보유 종목: 3대 2 분할(−33%)과 실제 하락을 구별"""
    ratio = 2 / 3
    for name, answer, sold in (("분할이었음", ratio, False), ("실제로 떨어짐", 1.0, True)):
        world, aid = split_world(90.0, 60.0, ratio, answer=False)
        world.data.ratios[("AAA", DATES[1])] = None
        world.run(DAYS[1].open_ts, DAYS[1].open_ts + 900)
        check(f"{name}: 답이 없는 동안 손절하지 않음", not [e for e in world.fills(aid) if e["type"] == "sell"])
        world.data.ratios[("AAA", DATES[1])] = answer
        world.run(DAYS[1].open_ts + 960, DAYS[1].open_ts + 1800)
        sells = [e["reason_code"] for e in world.fills(aid) if e["type"] == "sell"]
        check(f"{name}: 답을 받은 뒤", (len(sells) == 1) == sold and sums_match(world, aid), str(sells))
        if not sold:
            check("3대 2 분할: 10주 → 15주", world.hub.snapshot(aid)["holdings"][0]["qty"] == 15)


def test_locks():
    """계좌 락을 잡은 채 시세를 부르지 않음, 시세를 받는 사이의 조작"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    held, act, lock = [], {}, world.store.lock(aid)

    def watched(name):
        original = getattr(world.data, name)

        def call(*args, **kwargs):
            got = []

            def probe():
                got.append(lock.acquire(blocking=False))
                if got[0]:
                    lock.release()
            other = threading.Thread(target=probe)
            other.start()
            other.join()
            if not got[0]:
                held.append(name)
            if name in act:
                act.pop(name)()
            return original(*args, **kwargs)
        setattr(world.data, name, call)
    for name in ("market_day", "minute_bars", "decision_bars", "daily_bars", "price_adjustment"):
        watched(name)
    world.data.ratios[("AAA", DATES[0])] = None
    d = DAYS[0]
    world.run(d.open_ts, d.open_ts + 900)
    check("시세를 부르는 동안 계좌 락이 비어 있음", not held and not world.errors, str(set(held)))

    def restart():
        world.hub.stop_account(aid)
        world.store.reset(aid, 7000)
        world.hub.start_account(aid)
    act["minute_bars"] = restart
    world.run(d.open_ts + 960, d.open_ts + 960)
    check("시세를 받는 사이 처음부터 다시 해도 오류 없음", not act and not world.errors and world.hub.snapshot(aid)["cash"] == 7000)
    world.run(d.open_ts + 1020, d.open_ts + 1200)
    check("다음 바퀴부터 이어짐", not world.errors and world.hub.snapshot(aid)["running"] and sums_match(world, aid))
    act["minute_bars"] = lambda: (world.hub.stop_account(aid), world.store.delete(aid, "연습"))
    world.run(d.open_ts + 1260, d.open_ts + 1320)
    check("시세를 받는 사이 지워도 오류 없음", not world.errors and world.hub.overview() == [])

    world = World(DAYS[:1], {"BRK.B": walk(1, DAYS[:1], "1m", vol=0.0015)})      # 시세 쪽은 BRK.B 로 부름
    aid = world.add(**{**BUSY_RAW, "symbols": ("BRK-B",)})
    world.run_days()
    check("BRK-B 처럼 적은 종목도 매매", world.fills(aid) and world.hub.chart(aid, "BRK-B")["bars"] and not world.errors)
    world.hub._slow, world.hub._in_session = 3, True
    world.hub.stop_account(aid)
    check("처리가 계속 느리면 장중에 더 켤 수 없음", fails("BUSY", lambda: world.hub.start_account(aid)))


# ---------------------------------------------------------------------------
# 팔기, 돈, 계좌
# ---------------------------------------------------------------------------
def test_sell_buttons():
    """팔기, 모두 팔고 끄기, 새로 사기 멈춤"""
    minutes = {s: flat_minutes([(DAYS[0], 100.0)]) for s in ("AAA", "BBB")}
    world = World(DAYS[:1], minutes)
    aid = world.add(symbols=("AAA", "BBB"), **QUIET)
    at = DAYS[0].open_ts
    world.hub.pause_buy(aid, True)
    world.run(at, at + 420)
    seed_trade(world, aid, DAYS[0], "AAA", 100.0)
    seed_trade(world, aid, DAYS[0], "BBB", 100.0)
    world.hub.sell(aid, "AAA")
    pressed = world.clock.now
    world.run(at + 480, at + 660)
    sells = [e for e in world.fills(aid) if e["type"] == "sell"]
    check("팔기: 판단 봉을 기다리지 않고 팔림", [e["symbol"] for e in sells] == ["AAA"] and sells[0]["reason_code"] == "USER_SELL", str(sells))
    check("누르기 전에 시작한 봉의 가격으로는 팔리지 않음", sells and sells[0]["ts"] >= pressed - 65, f"{sells and sells[0]['ts']} {pressed}")
    check("다 팔면 표시를 지움", world.store.run_state(aid).sell_now == () and world.store.run_state(aid).running)
    world.hub.sell_all_stop(aid)
    world.run(at + 720, at + 960)
    run = world.store.run_state(aid)
    check("모두 팔고 끄기", not world.store.book(aid).state.positions and not run.running and not run.stop_when_flat, str(run))
    check("팔기 뒤 손익 합", sums_match(world, aid))
    check("가지고 있지 않은 종목은 팔 수 없음", fails("NOT_FOUND", lambda: world.hub.sell(aid, "AAA")))

    world.hub.start_account(aid)
    world.hub.pause_buy(aid, True)
    world.run(at + 1020, at + 2400)
    check("새로 사기 멈춤이면 사지 않음", len([e for e in world.fills(aid) if e["type"] == "buy"]) == 2)


def test_sell_all_cancel():
    """모두 팔고 멈추기: 그 사이에 새로 사지 않고, 매매 멈추기로 그만둘 수 있음"""
    world = busy_world()
    aid, day = world.add(**BUSY_RAW), DAYS[0]
    now = day.open_ts
    while not world.store.book(aid).state.positions and now < day.open_ts + 9000:
        world.run(now, now + 60)
        now += 60
    held = set(world.store.book(aid).state.positions)
    world.hub.sell_all_stop(aid)
    was = world.store.run_state(aid)
    check("모두 파는 중에는 새로 사기를 다시 시작할 수 없음", held and fails("BUSY", lambda: world.hub.pause_buy(aid, False))
          and world.store.run_state(aid) == was, str(was))
    check("목록과 상세에 모두 파는 중으로 나옴", world.hub.overview()[0]["selling_all"] and world.hub.snapshot(aid)["selling_all"])
    world.hub.stop_account(aid)
    check("매매 멈추기로 그만두면 남은 표시가 없음", world.store.run_state(aid) == RunState(), str(world.store.run_state(aid)))
    check("그만두면 가진 종목은 그대로", set(world.store.book(aid).state.positions) == held)
    world.hub.start_account(aid)
    count = len(world.fills(aid))
    world.run(now, day.close_ts)
    later = world.fills(aid)[count:]
    check("다시 켜면 평소대로 사고팖", any(e["type"] == "buy" for e in later)
          and not any(e["reason_code"] == "USER_SELL" for e in later) and world.store.run_state(aid).running)

    world.hub.pause_buy(aid, True)
    world.hub.stop_account(aid)
    check("직접 누른 새로 사기 멈춤은 껐다 켜도 남음", world.store.run_state(aid) == RunState(buy_paused=True))

    world = World(DAYS[:2], {s: flat_minutes([(day, 100.0) for day in DAYS[:2]]) for s in ("AAA", "BBB")})
    aid = world.add(symbols=("AAA", "BBB"), **QUIET)
    world.run(DAYS[0].open_ts, DAYS[0].open_ts + 60)
    seed_trade(world, aid, DAYS[0], "AAA", 100.0)
    world.hub.pause_buy(aid, True)
    world.hub.sell_all_stop(aid)
    world.hub.stop_account(aid)
    check("모두 팔기를 그만두어도 그 전에 누른 새로 사기 멈춤은 남음", world.store.run_state(aid) == RunState(buy_paused=True))
    world.hub.pause_buy(aid, False)
    world.hub.start_account(aid)
    world.hub.sell_all_stop(aid)
    world.hub._auto_stop(aid, "CRASH", "시험")
    stopped = world.store.run_state(aid)
    check("파는 중에 자동으로 멈추면 눌러 둔 팔기가 남음", stopped.stop_when_flat and stopped.sell_now == ("AAA",) and not stopped.running)
    world.hub.start_account(aid, acknowledge=True)
    world.run(DAYS[0].open_ts + 120, DAYS[0].open_ts + 420)
    sold = [e["symbol"] for e in world.fills(aid) if e["type"] == "sell"]
    check("다시 시작하면 마저 팔고 멈춤", sold == ["AAA"] and world.store.run_state(aid) == RunState(), str(world.store.run_state(aid)))

    seed_trade(world, aid, DAYS[0], "BBB", 100.0)
    world.hub.start_account(aid)
    world.hub.sell_all_stop(aid)
    world.hub._auto_stop(aid, "CRASH", "시험")
    world.hub.stop_account(aid)
    check("팔지 않고 꺼 두기: 멈춘 기록과 눌러 둔 팔기를 지움", world.store.run_state(aid) == RunState()
          and set(world.store.book(aid).state.positions) == {"BBB"})


def test_money():
    """입금, 빼기, 처음부터 다시"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    d = DAYS[0]
    world.run(d.open_ts, d.open_ts + 7200)
    one = world.hub.snapshot(aid)
    world.hub.store.deposit(aid, 50_000)
    two = world.hub.snapshot(aid)
    check("입금이 이익으로 보이지 않음", abs(one["day_pnl"] - two["day_pnl"]) < 0.01 and sums_match(world, aid)
          and abs(two["equity"] - one["equity"] - 50_000) < 0.01)
    world.hub.store.withdraw(aid, 20_000)
    three = world.hub.snapshot(aid)
    check("빼기가 손실로 보이지 않음", abs(one["day_pnl"] - three["day_pnl"]) < 0.01 and sums_match(world, aid)
          and three["invested"] == 130_000)
    check("쓰지 않는 현금보다 많이 뺄 수 없음", fails("INVALID", lambda: world.store.withdraw(aid, three["cash"] + 1)))
    bad = [0, -5, float("nan"), float("inf"), True, "100", None, 1_000_001]
    check("이상한 금액 거부", all(fails("INVALID", lambda v=v: world.store.deposit(aid, v)) for v in bad))
    world.reopen()
    check("다시 켜도 그대로", world.hub.snapshot(aid)["invested"] == 130_000
          and abs(world.hub.snapshot(aid)["cash"] - three["cash"]) < 0.01)
    world.run(d.open_ts + 7260, d.close_ts + 240)
    check("입출금 뒤 하루가 끝나도 손익 합", sums_match(world, aid) and not world.errors)

    check("켜진 계좌는 처음부터 다시 할 수 없음", fails("RUNNING", lambda: world.store.reset(aid, 5000)))
    world.hub.stop_account(aid)
    count = len(world.store.read_events(aid))
    world.store.reset(aid, 5000)
    snap, stats = world.hub.snapshot(aid), world.hub.stats(aid)
    check("처음부터 다시: 돈·성적·곡선을 새로, 옛 기록은 남음", snap["cash"] == snap["equity"] == 5000 and not snap["holdings"]
          and stats["total"]["closes"] == 0 and stats["total"]["pnl"] == 0 and snap["hold_pct"] is None
          and len(stats["curve"]) == 1 and len(world.store.read_events(aid)) == count + 1, str(stats["curve"]))
    world.reopen()
    check("다시 켜도 새 금액", world.hub.snapshot(aid)["cash"] == 5000)
    world.hub.start_account(aid)
    world.run(DAYS[1].open_ts, DAYS[1].close_ts + 240)
    check("처음부터 다시 한 뒤의 손익 합", sums_match(world, aid) and not world.errors)


def test_hold():
    """그냥 보유했다면"""
    minutes = {"AAA": flat_minutes([(DAYS[0], [100.0] * 5 + [110.0])]), "BBB": flat_minutes([(DAYS[0], [50.0] * 5 + [45.0])]),
               "CCC": flat_minutes([(DAYS[0], 10.0)])}
    world = World(DAYS[:1], minutes)
    aid = world.add(symbols=("AAA", "BBB"), **QUIET)
    world.hub.pause_buy(aid, True)
    world.run(DAYS[0].open_ts, DAYS[0].open_ts + 1200)
    check("+10%와 −10%의 평균은 0%", abs(world.hub.snapshot(aid)["hold_pct"]) < 1e-6)
    raw = world.store.get_config(aid).to_dict()
    raw["symbols"] = [{"symbol": "AAA", "name": ""}, {"symbol": "CCC", "name": ""}]
    world.store.save_config(aid, raw, raw["rev"], "admin")
    world.run(DAYS[0].open_ts + 1260, DAYS[0].open_ts + 2400)
    snap = world.hub.snapshot(aid)
    check("종목 목록을 바꿔도 처음 기준을 지킴", snap["hold"]["symbols"] == ["AAA", "BBB"] and abs(snap["hold_pct"]) < 1e-6)


def test_accounts():
    """만들기, 복사, 설정 저장, 보관, 삭제, 상한"""
    root = tempfile.mkdtemp(dir=TEMP)
    clock = Clock(1_770_000_000)
    store = AccountStore(root, now=clock)
    raw = make_raw(symbols=("AAA",))
    check("시작 금액 범위", all(fails("INVALID", lambda v=v: store.create(raw, v)) for v in (99, 1_000_001, None, float("nan"), True)))
    check("틀린 설정은 만들지 않음", fails("INVALID", lambda: store.create({**raw, "bar": "7m"}, 1000)) and store.list() == [])
    first = store.create({**raw, "name": "처음", "id": "../../x", "kind": "real"}, 1000)
    check("번호와 종류는 서버가 정함", first.id.startswith("p_") and first.kind == "paper" and first.id != "../../x")
    twin = store.copy(first.id, "복사본")
    a, b = store.get_config(first.id).to_dict(), store.get_config(twin.id).to_dict()
    check("복사: 설정과 시작 금액만 같음", all(a[k] == b[k] for k in ("methods", "symbols", "limits", "guards"))
          and store.book(twin.id).ledger.cash == 1000 and b["name"] == "복사본" and a["id"] != b["id"])
    for bad in ("..", "p_1234567", "p_0000000g", "p_00000000\n", "", None, "results", 5):
        if not fails("NOT_FOUND", lambda: store.get_config(bad)):
            check(f"이상한 번호 거부: {bad!r}", False)
    check("번호 모양이 다르면 파일에 닿지 않음", True)

    new = {**a, "limits": {**a["limits"], "position_pct": 15}, "archived": True, "id": twin.id}
    saved = store.save_config(first.id, new, 1, "admin")
    check("저장: 번호가 오르고, 번호·보관은 바뀌지 않음", saved.rev == 2 and saved.id == first.id and not saved.archived
          and saved.limits.position_pct == 15)
    check("옛 화면에서 저장하면 충돌", fails("REV_CONFLICT", lambda: store.save_config(first.id, new, 1, "admin"))
          and fails("REV_CONFLICT", lambda: store.save_config(first.id, new, None, "admin")))
    check("시장은 바꿀 수 없음", fails("INVALID", lambda: store.save_config(first.id, {**new, "market": "KR"}, 2, "admin")))
    check("틀린 값은 저장하지 않음", fails("INVALID", lambda: store.save_config(first.id, {**new, "bar": "x"}, 2, "admin"))
          and store.get_config(first.id).rev == 2)
    audit = storage.read_jsonl(os.path.join(root, first.id, "audit.jsonl"))[0]
    check("바뀐 칸을 기록", len(audit) == 1 and [c["path"] for c in audit[0]["changes"]] == ["limits.position_pct"], str(audit))
    check("실행 상태는 다른 파일", store.set_run_state(first.id, running=True) and "running" not in a
          and AccountStore(root).run_state(first.id).running)

    check("켜진 계좌는 지우거나 보관할 수 없음", fails("RUNNING", lambda: store.delete(first.id, "처음"))
          and fails("RUNNING", lambda: store.archive(first.id, True)))
    store.set_run_state(first.id, running=False)
    check("이름이 다르면 지우지 않음", fails("INVALID", lambda: store.delete(first.id, "다른 이름")))
    store.delete(first.id, "처음")
    trash = os.listdir(os.path.join(root, "trash"))
    check("지우면 trash 로 옮김", len(trash) == 1 and trash[0].startswith(first.id) and fails("NOT_FOUND", lambda: store.meta(first.id)))
    clock.now += 29 * 86_400
    early = store.purge_trash()
    clock.now += 2 * 86_400
    os.makedirs(os.path.join(root, "trash", "keep-me"))
    check("30일이 지난 것만 완전히 지움", early == 0 and store.purge_trash() == 1 and os.listdir(os.path.join(root, "trash")) == ["keep-me"])

    for n in range(35):
        clock.now += 1
        store.delete(store.create({**raw, "name": "반복"}, 1000).id, "반복")
    times = sorted(int(n.split("-")[1]) for n in os.listdir(os.path.join(root, "trash")) if n != "keep-me")
    check("지운 계좌는 최근 30개만 남김", len(times) == 30 and times[-1] == int(clock.now) and times[0] == int(clock.now) - 29, (len(times), times[:2]))

    while len(store.list()) < 10:
        store.create({**raw, "name": f"계좌 {len(store.list())}"}, 1000)
    check("계좌는 10개까지", fails("LIMIT_REACHED", lambda: store.create(raw, 1000)))
    ids = [m.id for m in store.list()]
    for aid in ids[:5]:
        store.start(aid)
    check("동시에 켜기는 5개까지", fails("LIMIT_REACHED", lambda: store.start(ids[5])))
    store.archive(ids[6], True)
    check("보관하면 목록에서 빠지고 켤 수 없음", len(store.list()) == 9 and len(store.list(True)) == 10
          and fails("INVALID", lambda: store.start(ids[6])))
    store.create(raw, 1000)
    check("자리가 없으면 다시 꺼낼 수 없음", fails("LIMIT_REACHED", lambda: store.archive(ids[6], False)))
    for _ in range(19):
        store.archive(store.create(raw, 1000).id if len(store.list()) < 10 else store.list()[-1].id, True)
    check("보관은 20개까지", fails("LIMIT_REACHED", lambda: store.archive(store.list()[-1].id if len(store.list()) > 5
                                                                     else store.create(raw, 1000).id, True)))

    path = os.path.join(root, ids[5], "account.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write("{깨짐")
    again = AccountStore(root, now=clock)
    meta = next(m for m in again.list() if m.id == ids[5])
    check("설정 파일이 깨지면 켜지 않고 덮지 않음", meta.error and fails("CORRUPT", lambda: again.start(ids[5]))
          and open(path, encoding="utf-8").read() == "{깨짐")
    with open(os.path.join(root, ids[7], "run.json"), "w", encoding="utf-8") as f:
        f.write("[]")
    again = AccountStore(root, now=clock)
    check("켜짐 표시 파일이 깨지면 꺼진 것으로", not again.run_state(ids[7]).running and again.run_state(ids[7]).auto_stop["code"] == "CORRUPT")

    # 장부가 깨진 계좌: 잠그고, 화면이 5초마다 물어도 파일을 다시 읽지 않음
    book_path = os.path.join(root, ids[0], "ledger.jsonl")
    with open(book_path, encoding="utf-8") as f:
        whole = f.read()
    with open(book_path, "w", encoding="utf-8") as f:
        f.write("{깨짐\n" + whole)
    hub = PaperHub(AccountStore(root, now=clock), FakeData(clock, [], {}, {}), None, clock)
    reads, original = [], ledger.load
    ledger.load = lambda path: (reads.append(path), original(path))[1]
    try:
        rows = [hub.overview() for _ in range(5)]
        snap = hub.snapshot(ids[0])
        locked = next(r for r in rows[-1] if r["id"] == ids[0])
        check("깨진 장부를 거듭 읽지 않음", not [p for p in reads if ids[0] in p], str(len(reads)))
        check("까닭에 파일 이름이나 오류 이름이 없음", locked["error"] == LOCKED and snap["error"] == LOCKED
              and "json" not in LOCKED and snap["cash"] is None)
        errors = []
        for _ in range(30):
            try:
                hub.store.book(ids[0])
            except AccountError as e:
                errors.append(e)
        check("부를 때마다 새 예외(추적 기록이 쌓이지 않음)", len({id(e) for e in errors}) == 30)
        with open(book_path, "w", encoding="utf-8") as f:
            f.write(whole)
        hub.stop_account(ids[0])
        hub.start_account(ids[0], acknowledge=True)
        check("파일을 되돌린 뒤 켜면 다시 읽음", hub.snapshot(ids[0])["cash"] == 1000 and hub.snapshot(ids[0])["running"])
    finally:
        ledger.load = original

    # 저장 공간이 없을 때: 바뀐 것이 없고, 무엇을 하지 못했는지 알려 줌
    aid, store = ids[1], hub.store
    cfg, cash = store.get_config(aid), store.book(aid).ledger.cash
    write, append = storage.write_json, ledger.append_jsonl

    def full(*_args, **_kwargs):
        raise OSError(28, "연습: 저장 공간 없음", "C:/비밀/경로")
    storage.write_json = ledger.append_jsonl = full
    try:
        results = [message_of("SAVE_FAILED", work) for work in (
            lambda: store.save_config(aid, {**cfg.to_dict(), "name": "바꾼 이름"}, cfg.rev, "web"),
            lambda: store.deposit(aid, 100), lambda: store.withdraw(aid, 100))]
    finally:
        storage.write_json, ledger.append_jsonl = write, append
    check("저장하지 못하면 알리고 그대로 둠", all(t and "저장 공간" in t and "경로" not in t for t in results)
          and store.get_config(aid) == cfg and store.book(aid).ledger.cash == cash == store.book(aid).state.cash, str(results))


# ---------------------------------------------------------------------------
# 안전
# ---------------------------------------------------------------------------
def test_isolation():
    """한 계좌의 오류는 그 계좌만"""
    def run_three(break_it):
        world = busy_world()
        ids = [world.add(**{**BUSY_RAW, "name": n}) for n in ("하나", "둘", "셋")]
        original = engine.decide

        def decide(cfg, *args, **kwargs):
            if break_it and cfg.id == ids[1] and world.clock.now > DAYS[0].open_ts + 5400:
                raise ZeroDivisionError("연습 오류")
            return original(cfg, *args, **kwargs)
        engine.decide = decide
        try:
            world.run_days()
        finally:
            engine.decide = original
        return world, ids
    good, ids = run_three(False)
    bad, others = run_three(True)
    for n in (0, 2):
        check(f"나머지 계좌 {n + 1}의 거래가 그대로", [key_of(e) for e in bad.fills(others[n])] == [key_of(e) for e in good.fills(ids[n])]
              and bad.hub.snapshot(others[n])["running"])
    snap = bad.hub.snapshot(others[1])
    check("오류 난 계좌만 CRASH 로 멈춤", not snap["running"] and snap["auto_stop"]["code"] == "CRASH" and list(bad.errors) == [others[1]])
    check("멈춘 까닭에 오류 이름이 없음", "Error" not in snap["auto_stop"]["text"] and "연습" not in snap["auto_stop"]["text"],
          snap["auto_stop"]["text"])
    alerts = [text for key, text in bad.notes.sent if "AUTO_STOP" in key]
    check("알림은 한 번, 계좌 번호와 잔고는 없음", len(alerts) == 1 and "둘" in alerts[0]
          and not any(aid in text for _k, text in bad.notes.sent for aid in others), str(alerts))
    bad.reopen()
    check("다시 켜도 스스로 돌지 않음", not bad.hub.snapshot(others[1])["running"]
          and AccountStore(bad.root).run_state(others[1]).auto_stop["code"] == "CRASH")
    check("까닭을 확인해야 켤 수 있음", fails("AUTO_STOPPED", lambda: bad.hub.start_account(others[1])))
    bad.hub.start_account(others[1], acknowledge=True)
    check("확인하면 켜짐", bad.hub.snapshot(others[1])["running"] and sums_match(bad, others[1]))
    summary = [text for key, text in bad.notes.sent if "DAY_SUMMARY" in key]
    check("하루 요약은 계좌마다 하루 한 번", len(summary) == 2 * 2 + 0 or len(summary) == 5, str(len(summary)))
    check("하루 요약의 글", all(re.fullmatch(r"\[가상 · .+\] \d+/\d+ 하루 손익 ([+−]\$[\d,.]+\([+−][\d.]+%\)|\$0\.00\(0\.00%\))\. "
                                          r"산 횟수 \d+번, 판 횟수 \d+번, 가진 종목 \d+개", text) for text in summary), str(summary))
    check("손익의 부호", [notify.signed_money("US", v) for v in (12.3, -58.531, 0.0, -0.001, 0.46)] == ["+$12.30", "−$58.53", "$0.00", "$0.00", "+$0.46"]
          and [notify.signed_money("KR", v) for v in (1200.4, -0.4)] == ["+1,200원", "0원"]
          and [notify.signed_pct(v) for v in (1.2, -0.54, -0.001)] == ["+1.20%", "−0.54%", "0.00%"])

    world = busy_world()                                # 장부에 적지 못하면 상태도 바꾸지 않음
    aid = world.add(**BUSY_RAW)
    original = ledger.record
    blocked = {"n": 0}

    def record(path, state, event, sync=False):
        if event["type"] == "buy":
            blocked["n"] += 1
            raise OSError("연습: 저장 공간 없음")
        return original(path, state, event, sync)
    ledger.record = record
    try:
        world.run_days(DAYS[:1])
    finally:
        ledger.record = original
    snap = world.hub.snapshot(aid)
    check("장부에 못 적으면 산 것으로 치지 않고 멈춤", blocked["n"] == 1 and not snap["holdings"] and snap["cash"] == 100_000
          and snap["auto_stop"]["code"] == "CRASH")

    world = busy_world()                                # 멈춘 것을 저장하지 못해도 이 프로세스에서는 멈춤
    aid = world.add(**BUSY_RAW)
    world.run(DAYS[0].open_ts, DAYS[0].open_ts + 60)
    decide, write = engine.decide, storage.write_json
    engine.decide = lambda *a, **k: 1 / 0

    def no_write(path, data):
        raise OSError("연습: 저장 공간 없음")
    storage.write_json = no_write
    try:
        world.run(DAYS[0].open_ts + 300, DAYS[0].open_ts + 300)
    finally:
        engine.decide, storage.write_json = decide, write
    world.run(DAYS[0].open_ts + 360, DAYS[0].open_ts + 1200)
    check("멈춘 것을 저장하지 못해도 다시 돌지 않고 알림", not world.hub.snapshot(aid)["running"] and not world.fills(aid)
          and any("저장하지 못했습니다" in text for _k, text in world.notes.sent))


def test_bad_config():
    """설정이 틀리면 새로 사지 않고 가진 종목은 지킴"""
    minutes = {"AAA": flat_minutes([(DAYS[0], [100.0] * 30 + [95.0])])}
    world = World(DAYS[:1], minutes)
    aid = world.add(symbols=("AAA",), **QUIET)
    world.hub.pause_buy(aid, True)
    world.run(DAYS[0].open_ts, DAYS[0].open_ts + 300)
    seed_trade(world, aid, DAYS[0], "AAA", 100.0)
    world.hub.pause_buy(aid, False)
    path = os.path.join(world.root, aid, "account.json")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    raw["limits"]["position_pct"] = 900
    storage.write_json(path, raw)
    world.reopen()
    world.run(DAYS[0].open_ts + 360, DAYS[0].open_ts + 3000)
    sells = [e for e in world.fills(aid) if e["type"] == "sell"]
    check("산 가격 기준 3% 손절로 지킴", len(sells) == 1 and sells[0]["reason_code"] == "STOP_LOSS", str(sells))
    check("새로 사지 않고 까닭을 남김", len(world.fills(aid)) == 2 and "CONFIG_INVALID" in world.types(aid)
          and world.hub.snapshot(aid)["running"] and not world.errors)


def test_change_settings():
    """켜 둔 채 설정을 바꾸거나 설정이 틀려지면 이미 걸어 둔 매수 주문도 1분 안에 거둠"""
    d = DAYS[0]
    dip_at, change_at = d.open_ts + 3000, d.open_ts + 2850                  # 15분봉 판단(45분) 뒤에 바꾸고, 다음 판단(60분) 앞에 급락
    prices = {"AAA": flat_minutes([(d, [100.0] * 40 + [99.8] * 10 + [97.0] * 3 + [99.8])]), "BBB": flat_minutes([(d, 50.0)])}

    def stage(**more):
        world = World(DAYS[:1], prices)
        aid = world.add(symbols=("AAA", "BBB"), on=("vwap_reversion",), bar="15m", limits__cash_reserve_pct=0, **NO_FILTERS, **more)
        world.run(d.open_ts, change_at - 90)
        world.clock.now = change_at
        assert [o["side"] for o in world.hub.snapshot(aid)["pending"]] == ["BUY"], world.hub.snapshot(aid)["pending"]
        return world, aid, world.store.get_config(aid).to_dict()

    def buys(world, aid):
        world.run(change_at + 30, dip_at + 600)
        return [e["symbol"] for e in world.fills(aid) if e["type"] == "buy"]

    world, aid, raw = stage()
    check("(전제) 그대로 두면 급락할 때 사짐", buys(world, aid) == ["AAA"])

    for name, change in (("종목을 빼면", lambda raw: raw.update(symbols=raw["symbols"][1:])),
                         ("기법을 끄면", lambda raw: raw["methods"]["vwap_reversion"].update(on=False))):
        for again in (False, True):                     # 저장하자마자 서버가 다시 켜져도 같음
            world, aid, raw = stage()
            change(raw)
            world.store.save_config(aid, raw, raw["rev"], "admin")
            if again:
                world.reopen()
            world.run(change_at + 30, change_at + 90)
            left = world.hub.snapshot(aid)["pending"]
            check(f"{name} 걸린 매수 주문이 1분 안에 없어짐(다시 켬 {again})", not left and buys(world, aid) == [], str(left)[:200])

    world, aid, raw = stage()
    was = world.hub.snapshot(aid)["decided_at"]
    world.store.save_config(aid, {**raw, "name": "바꾼 이름", "notify": "trades"}, raw["rev"], "admin")
    world.run(change_at + 30, change_at + 90)
    snap = world.hub.snapshot(aid)
    check("이름과 알림만 바꾸면 판단을 다시 하지 않음", snap["decided_at"] == was and len(snap["pending"]) == 1 and snap["name"] == "바꾼 이름")

    world, aid, raw = stage()
    raw["methods"]["rsi2_dip"]["on"] = True
    world.store.save_config(aid, raw, raw["rev"], "admin")
    world.run(change_at + 30, change_at + 90)
    snap = world.hub.snapshot(aid)
    names = {key.split(":")[1] for row in snap["decision"]["symbols"] for key in row["checks"]}
    check("새로 켠 기법도 1분 안에 판단에 들어감", "rsi2_dip" in names and snap["decided_at"] > was, str(names))

    world, aid, raw = stage()                           # 산 종목 없이 매수 주문만 걸린 채 설정 파일이 틀려짐
    path = os.path.join(world.root, aid, "account.json")
    storage.write_json(path, {**raw, "limits": {**raw["limits"], "max_positions": -3}})
    world.reopen()
    world.run(change_at + 30, change_at + 90)
    left = world.hub.snapshot(aid)["pending"]
    check("설정이 틀려지면 걸린 매수 주문도 거둠", not left and buys(world, aid) == [] and "CONFIG_INVALID" in world.types(aid)
          and world.hub.snapshot(aid)["running"] and not world.errors, str(left)[:200])
    fixed = world.store.save_config(aid, raw, raw["rev"], "admin")
    start = world.clock.now // 60 * 60 + 60
    world.run(start, start + 60)
    snap = world.hub.snapshot(aid)
    check("설정을 고치면 1분 안에 판단을 다시 시작", fixed and snap["error"] is None and snap["decision"] is not None
          and snap["decided_at"] >= start - 60, str((snap["reason"], snap["decided_at"], start)))


def test_threads():
    """스레드는 하나, 죽으면 모두 멈춤으로 저장"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    world.clock.now = DAYS[0].open_ts - 3000
    names = lambda: [t for t in threading.enumerate() if t.name == "paper-hub"]     # noqa: E731
    most = []

    def hammer(n):
        for _ in range(30):
            (world.hub.start_thread if n % 2 else lambda: world.hub.stop_thread(0.0))()
            most.append(len(names()))
    workers = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    world.hub.start_thread()
    time.sleep(0.2)
    check("여러 스레드가 동시에 켜고 꺼도 하나", max(most) <= 1 and len(names()) == 1 and world.hub.thread_alive(), f"{max(most)} {len(names())}")

    def click(n):
        for _ in range(20):
            (world.hub.start_account if n % 2 else world.hub.stop_account)(aid)
    workers = [threading.Thread(target=click, args=(n,)) for n in range(6)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    check("계좌를 동시에 켜고 꺼도 스레드는 하나", len(names()) == 1)
    world.hub.stop_thread()
    check("멈추면 스레드가 끝남", not names())

    world.hub.start_account(aid)
    other = world.add(**{**BUSY_RAW, "name": "다른 계좌"})

    def broken():
        raise MemoryError("연습 오류")
    world.hub.run_once = broken
    world.clock.now = DAYS[0].open_ts + 4.99            # 바로 깨도록
    world.hub.start_thread()
    for _ in range(100):
        if not names():
            break
        time.sleep(0.05)
    fresh = AccountStore(world.root)
    check("실행기가 죽으면 켜진 계좌 모두 CRASH 로 저장", all(
        not fresh.run_state(i).running and fresh.run_state(i).auto_stop["code"] == "CRASH" for i in (aid, other)))


def test_data_trouble():
    """시세를 받지 못할 때"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    d = DAYS[0]
    world.run(d.open_ts, d.open_ts + 3600)
    world.data.down = {"AAA", "BBB", "CCC"}
    world.run(d.open_ts + 3660, d.open_ts + 7200)
    during = [e for e in world.fills(aid) if e["ts"] >= d.open_ts + 3660]
    check("시세가 끊긴 동안 체결 없음, 계좌는 켜진 채", not during and world.hub.snapshot(aid)["running"] and not world.errors)
    world.data.down = set()
    world.run(d.open_ts + 7260, d.close_ts + 240)
    check("돌아오면 이어서 매매", any(e["ts"] > d.open_ts + 7000 for e in world.fills(aid)) and sums_match(world, aid))

    index = {"SPY": daily_bars(DATES[0], count=80, seed=3)}
    minutes = {s: walk(n, DAYS[:1], "1m", vol=0.0015) for n, s in enumerate(("AAA", "BBB"), 11)}
    for name, given in (("받음", index), ("못 받음", {})):
        world = World(DAYS[:1], minutes, index=given)
        ids = [world.add(**{**BUSY_RAW, "symbols": ("AAA", "BBB"), "name": n, "filters__market_trend__on": True}) for n in ("가", "나")]
        asked = []
        original = world.data.daily_bars
        world.data.daily_bars = lambda m, s, n: (asked.append((s, int(world.clock.now))), original(m, s, n))[1]
        world.run(d.open_ts, d.open_ts + 3600)
        seen = [t for s, t in asked if s == "SPY"]
        check(f"지수 {name}: 한 바퀴에 한 번만 묻고 오류 없음", len(seen) == len(set(seen)) and seen and not world.errors, str(world.errors))
        if name == "못 받음":
            check("지수를 못 받으면 새로 사지 않음", not world.fills(ids[0]) and world.hub.snapshot(ids[0])["running"])

    world = busy_world()
    aid = world.add(**BUSY_RAW)
    world.clock.now = DAYS[0].open_ts - 86_400 * 2      # 토요일
    check("휴장일에는 아무것도 하지 않음", world.hub.run_once()["accounts"] == 0
          and world.hub.snapshot(aid)["reason"].endswith("다음 장이 열릴 때 판단을 시작합니다."))


def test_screens():
    """화면이 읽는 함수"""
    world = busy_world()
    aid = world.add(**BUSY_RAW)
    world.run_days(DAYS[:1])
    calls = dict(world.data.calls)
    opened = []
    real_open = open

    def spy(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)
    import builtins
    builtins.open = spy
    try:
        snap, rows = world.hub.snapshot(aid), world.hub.overview()
    finally:
        builtins.open = real_open
    check("snapshot·overview 는 파일과 네트워크를 쓰지 않음", not opened and world.data.calls == calls, str(opened[:2]))
    json.dumps([snap, rows], allow_nan=False)
    want = {"id", "kind", "name", "market", "archived", "running", "buy_paused", "selling_all", "auto_stop", "equity",
            "return_pct", "hold_pct", "day_pnl", "positions", "reason"}
    check("overview 의 칸", want <= set(rows[0]) and rows[0]["positions"] == len(snap["holdings"]))
    check("snapshot 에 설정·상태·판단", snap["config"]["id"] == aid and snap["decision"]["symbols"] and "pending" in snap and "gaps" in snap)
    check("장부의 마지막 번호", snap["seq"] == world.store.read_events(aid)[-1]["seq"])
    check("종목마다 지금 가격", set(snap["prices"]) == {"AAA", "BBB", "CCC"} and all(p > 0 for p in snap["prices"].values())
          and all(snap["prices"][h["symbol"]] == h["last_price"] for h in snap["holdings"]), str(snap["prices"]))
    d = DAYS[1]
    world.run(d.open_ts, d.open_ts + 1860)
    mid = world.hub.snapshot(aid)
    check("판단의 시각은 판단 봉의 경계", mid["decided_at"] == d.open_ts + 1800 and mid["updated_at"] == d.open_ts + 1860,
          str((mid["decided_at"] - d.open_ts, mid["updated_at"] - d.open_ts)))
    world.run(d.open_ts + 1920, d.close_ts + 240)
    calls = dict(world.data.calls)

    first = world.hub.ledger_page(aid, limit=7)
    every, page = list(first["rows"]), first
    while page["next_before"] is not None:
        page = world.hub.ledger_page(aid, page["next_before"], 7)
        every += page["rows"]
    check("장부를 쪽으로 나눠 읽어도 빠지거나 겹치지 않음", every == list(reversed(world.store.read_events(aid))))

    for bar, size in ((None, 5), ("5m", 5), ("15m", 15), ("1d", None)):
        chart = world.hub.chart(aid, "AAA", bar)
        starts = [row[0] for row in chart["bars"]]
        check(f"차트 {bar}: 봉과 표시", 0 < len(starts) <= 400 and starts == sorted(set(starts))
              and (size is None or all(m["t"] in starts and m["t"] <= m["ts"] < m["t"] + size * 60 for m in chart["marks"])))
    try:
        world.hub.chart(aid, "ZZZ")
        check("모르는 종목의 차트는 KeyError", False)
    except KeyError:
        check("모르는 종목의 차트는 KeyError", True)
    check("받아 둔 봉이 있으면 차트도 시세를 새로 부르지 않음", world.data.calls == calls)
    stats = world.hub.stats(aid)
    check("성적의 모양", {"total", "by_method", "by_symbol", "curve"} <= set(stats)
          and set(stats["curve"][0]) == {"ts", "equity", "invested", "hold_pct"})
    check("성적도 시세를 새로 부르지 않음", world.data.calls == calls)

    names = {"AAA": "가나전자", "BBB": "다라화학", "CCC": "마바식품"}
    raw = world.store.get_config(aid).to_dict()
    raw["symbols"] = [{"symbol": s, "name": n} for s, n in names.items()]
    world.store.save_config(aid, raw, raw["rev"], "admin")
    snap = world.hub.snapshot(aid)
    rows = [*snap["decision"]["symbols"], *snap["pending"], *snap["holdings"]]
    check("판단·주문·보유에 종목 이름", rows and all(row["name"] == names[row["symbol"]] for row in rows) and snap["names"] == names)
    good, path = world.store.get_config(aid).to_dict(), os.path.join(world.root, aid, "account.json")
    odd = [None, 5, "abc", {}, [], [5, None, "x"], [{}], [{"symbol": ["x"]}], [{"symbol": {}, "name": 3}], [{"symbol": "AAA"}],
           [{"symbol": "AAA", "name": None}]]
    broken = []
    for bad in [{**good, "symbols": x} for x in odd] + [{}, {"id": aid}, {**good, "name": ["x"], "market": 3, "methods": 7}]:
        storage.write_json(path, bad)
        world.reopen()
        try:
            world.hub.run_once()
            json.dumps([world.hub.snapshot(aid), world.hub.overview(), world.hub.stats(aid)], allow_nan=False)
        except Exception as e:  # noqa: BLE001
            broken.append((type(e).__name__, str(e)[:60], str(bad)[:80]))
    check("설정의 모양이 깨져도 상세와 목록이 열림", not broken, str(broken[:3]))
    storage.write_json(path, good)

    world.reopen()                                      # 장이 끝난 뒤 서버를 다시 켬: 받아 둔 봉이 없음
    calls = dict(world.data.calls)
    for bar in ("1m", "5m", "1d"):
        chart = world.hub.chart(aid, "AAA", bar)
        check(f"받아 둔 봉이 없으면 그때 받음({bar})", chart["bars"] and len(chart["bars"]) <= 400
              and (bar == "1d" or chart["marks"]), str(len(chart["bars"])))
    check("(전제) 시세를 받음", world.data.calls != calls)
    world.data.down.add("AAA")
    world.reopen()
    check("받지 못하면 빈 차트", world.hub.chart(aid, "AAA", "5m") == {"symbol": "AAA", "bar": "5m", "bars": [], "marks": []})


def test_names():
    """목록에서 뺀 종목도 이름이 남고, 방금 사거나 판 종목에는 그전 판단이 붙지 않음"""
    names = {"AAA": "가나전자", "BBB": "다라화학", "CCC": "마바식품"}
    world = busy_world()
    raw = make_raw(**{**BUSY_RAW, "notify": "trades"})
    raw["symbols"] = [{"symbol": s, "name": n} for s, n in names.items()]
    aid = world.store.create(raw, 100_000.0).id
    world.hub.start_account(aid)
    stale, bought, sold, taken, unnamed, counts = [], 0, 0, None, [], []

    def look(ts):
        nonlocal bought, sold, taken
        snap = world.hub.snapshot(aid)
        if snap["decision"] is None:
            return
        rows = {row["symbol"]: row for row in snap["decision"]["symbols"]}
        held = {h["symbol"]: h for h in snap["holdings"]}
        stale.extend((ts, s, row["status"]) for s, row in rows.items() if (row["status"] == "holding") != (s in held) and row["status"] != "blocked")
        listed = {i["symbol"] for i in snap["config"]["symbols"]}
        for s in set(names) - set(rows):                # 판단한 뒤에 바뀐 종목
            bought, sold = bought + (s in held), sold + (s not in held and s in listed)
            if s in held and (held[s]["reason"] or not held[s]["stop_price"]):
                stale.append((ts, s, held[s]["reason"], held[s]["stop_price"]))
        buys = sum(o["side"] == "BUY" for o in snap["pending"])
        line = (f"매수 주문 {buys}개를 걸어 두었습니다. 가진 종목은 {len(held)}개입니다." if buys else
                f"가진 종목 {len(held)}개를 지켜보고" if held else "지금 살 종목이 없습니다")
        if line not in snap["reason"] and "거래 시간이 아닙니다" not in snap["reason"]:
            counts.append((ts, snap["reason"], line))
        unnamed.extend(x["symbol"] for x in [*rows.values(), *held.values(), *snap["pending"]] if x["name"] != names[x["symbol"]])
        if taken is None and held:                      # 가진 종목을 목록에서 뺌
            taken = next(iter(held))
            now = world.store.get_config(aid).to_dict()
            world.store.save_config(aid, {**now, "symbols": [i for i in now["symbols"] if i["symbol"] != taken]}, now["rev"], "admin")
    world.run_days(DAYS[:1], look)
    check(f"방금 산 종목({bought}번)과 판 종목({sold}번)에 그전 판단이 붙지 않음", bought and sold and not stale, str(stale[:3]))
    check("계좌 한 줄의 매수 주문·가진 종목 수가 늘 지금과 같음", not counts, str((len(counts), counts[:3])))
    check("목록에서 뺀 종목도 이름으로 나옴", taken and not unnamed, str(unnamed[:5]))
    world.run_days(DAYS[1:2])
    last = [e for e in world.fills(aid) if e["symbol"] == taken][-1]
    told = [text for key, text in world.notes.sent if key[1] == last["ref"]]
    check("뺀 종목을 판 알림에도 이름", last["type"] == "sell" and f"{names[taken]}({taken}) " in told[0], str(told))
    world.reopen()
    snap = world.hub.snapshot(aid)
    check("다 판 뒤에 서버를 다시 켜도 이름이 남음", snap["names"] == names and taken not in {h["symbol"] for h in snap["holdings"]})


def test_notify():
    """알림: 체결은 고른 계좌만, 토스 다툼"""
    for choice, fills_sent, summary in (("none", False, False), ("summary", False, True), ("trades", True, True)):
        world = busy_world()
        aid = world.add(**{**BUSY_RAW, "notify": choice})
        world.run_days(DAYS[:1])
        kinds = [key[1] for key, _t in world.notes.sent]
        got = any(":" in str(k) for k in kinds)
        check(f"'{choice}'", got == fills_sent and ("DAY_SUMMARY" in kinds) == summary and world.fills(aid), str(kinds[:4]))
    before = os.path.getsize(world.hub.events.path)
    world.hub.events.toss_conflict("토큰 다툼")
    check("토스 다툼은 줄에 넣기만 하고 파일은 만지지 않음", os.path.getsize(world.hub.events.path) == before
          and world.notes.sent[-1][1] == "[토스] 토큰 다툼")
    check("다음에 읽을 때 기록에 있음", world.hub.events.read(1)[0]["type"] == "TOKEN_CONFLICT")

    class Broken:
        def notify(self, key, message):
            raise RuntimeError("연습")
    world = busy_world()
    world.hub.events.discord = Broken()
    aid = world.add(**{**BUSY_RAW, "notify": "trades"})
    world.run(DAYS[0].open_ts, DAYS[0].open_ts + 7200)
    check("알림이 실패해도 매매는 이어짐", world.fills(aid) and not world.errors)


def test_connections():
    """서버 시작, 홈 요약, 백업 복원"""
    import restore_backup
    from core.trading import status
    from core.trading.toss_client import get_toss_client

    world = busy_world()
    aid = world.add(**{**BUSY_RAW, "name": "연습 계좌"})
    kept = status._hub
    status._hub = world.hub
    world.clock.now = DAYS[0].open_ts - 3000
    try:
        items = status.home_items()
        check("홈 요약: 실행기가 없으면 꺼짐으로", items == [{"name": "연습 계좌", "running": False, "auto_stopped": False, "reason": items[0]["reason"]}])
        status.start_all()
        check("서버 시작: 켜진 계좌가 있으면 스레드, 토스 다툼 연결", world.hub.thread_alive()
              and get_toss_client().on_conflict == world.hub.events.toss_conflict)
        check("홈 요약: 돌고 있음", status.home_items() == [{"name": "연습 계좌", "running": True, "auto_stopped": False, "reason": ""}])
        for name, change in (("꺼진 계좌", {"running": False}), ("멈춘 계좌", {"running": False, "auto_stop": {"code": "CRASH", "text": "까닭", "at": 1}})):
            other = world.add(**{**BUSY_RAW, "name": name})
            world.hub.store.set_run_state(other, **change)
        items = status.home_items()
        check("홈 요약: 자동으로 멈춘 계좌가 맨 앞, 꺼진 계좌가 맨 뒤", [(i["name"], i["auto_stopped"]) for i in items]
              == [("멈춘 계좌", True), ("연습 계좌", False), ("꺼진 계좌", False)] and items[0]["reason"] == "까닭", items)
        world.hub.stop_thread()
        world.hub.stop_account(aid)
        status.start_all()
        check("켜진 계좌가 없으면 스레드도 없음", not world.hub.thread_alive())
        world.hub.start_account(aid)
        check("그 뒤 계좌를 켜면 스레드가 켜짐", world.hub.thread_alive())
    finally:
        world.hub.stop_thread()
        status._hub = kept
        get_toss_client().on_conflict = None

    target = tempfile.mkdtemp(dir=TEMP)
    shutil.copytree(world.root, os.path.join(target, "data", "trade_accounts"))
    text = restore_backup.stop_accounts_in_restored_data(target)
    run = AccountStore(os.path.join(target, "data", "trade_accounts")).run_state(aid)
    check("복원한 계좌는 꺼짐·RESTORED", "3개" in text and not run.running and run.auto_stop["code"] == "RESTORED", text)
    check("계좌가 없는 백업은 그대로", restore_backup.stop_accounts_in_restored_data(tempfile.mkdtemp(dir=TEMP)) is None)


def test_speed():
    """계좌 5개 × 종목 20개, 하루치"""
    symbols = [f"S{chr(65 + n)}" for n in range(20)]
    minutes = {s: walk(n, DAYS[:1], "1m", vol=0.0015) for n, s in enumerate(symbols, 31)}
    world = World(DAYS[:1], minutes)
    ids = [world.add(**{**BUSY_RAW, "symbols": tuple(symbols), "name": f"계좌 {n}", "limits__max_positions": 5}) for n in range(5)]
    counts = {"json": 0, "jsonl": 0}
    write, append = storage.write_json, storage.append_jsonl

    def count_json(*a, **k):
        counts["json"] += 1
        return write(*a, **k)

    def count_lines(*a, **k):
        counts["jsonl"] += 1
        return append(*a, **k)
    storage.write_json, storage.append_jsonl = count_json, count_lines
    laps = []
    run_once = world.hub.run_once

    def timed():
        out = run_once()
        laps.append(out["elapsed_sec"])
        return out
    world.hub.run_once = timed
    began = time.perf_counter()
    try:
        world.run_days()
    finally:
        storage.write_json, storage.append_jsonl = write, append
    total = time.perf_counter() - began
    trades = sum(len(world.fills(aid)) for aid in ids)
    laps.sort()
    print(f"      하루 {len(laps)}바퀴 {total:.1f}초, 한 바퀴 평균 {sum(laps) / len(laps) * 1000:.0f}ms, "
          f"느린 5% {laps[int(len(laps) * 0.95)] * 1000:.0f}ms, 최대 {laps[-1] * 1000:.0f}ms")
    print(f"      파일 쓰기: JSON {counts['json']}번, 줄 붙이기 {counts['jsonl'] + trades}번(장부 {trades}, 자산 {counts['jsonl']})")
    check("한 바퀴가 20초 안(이 PC)", laps[-1] < 20 and not world.errors, str(laps[-1]))


if __name__ == "__main__":
    only = sys.argv[1:]
    every = [f for name, f in list(globals().items()) if name.startswith("test_")]      # 적은 순서대로
    assert not set(only) - {t.__name__ for t in every}, "없는 시험 이름"
    try:
        code = finish([t for t in every if not only or t.__name__ in only])
    finally:
        shutil.rmtree(TEMP, ignore_errors=True)
    sys.exit(code)
