"""공개 '판단 원리' 페이지의 예시 자료를 만듭니다 (설계 11장, ADR-0023).

지어낸 봉에 실제 판단 코드(core/trading 의 decide·step_account)를 그대로 돌려 api/static/trading/principles-data.js 를 씁니다.
실제 설정·종목·시세·잔고를 읽지 않고, 네트워크를 쓰지 않습니다. 결과를 손으로 고치지 않고 봉의 모양만 고릅니다.
난수는 random.Random(고정값).random() 만 쓰므로 언제 만들어도 같은 파일이 나옵니다.

파일 크기(600KB)를 지키려고 줄여 적는 것 (화면은 이 규칙대로 읽습니다)
- 숫자는 소수 2자리(체결 가격만 4자리).
- 판단 문장은 낱문장으로 나눠 맨 위 sentences 에 한 번씩만 적습니다. reasons[r] 와 fills[].reason 은 그 번호
  목록이고 화면은 번호.map(n => sentences[n]).join(" ") 로 잇습니다.
- 단계의 v 에는 값이 있는 칸만 적습니다(없는 칸 = 없음). 현재가는 그 봉의 종가(bars[i][4])라 적지 않습니다.
- c 에는 '살 가격이 0보다 큼' 줄과, 처음부터 켜져 있는 거르개(거래대금, 장 시작·끝)가 통과한 줄을 적지 않습니다.
  그 거르개를 보여 주는 예에는 모두 적습니다.
- variants.items 는 잘된 예와 다른 것만 적습니다. 화면은 {...examples[0], ...item} 으로 합치고,
  단계는 {...examples[0].steps[i], ...item.steps[i]} 로 합칩니다. 문장 표(reasons)는 잘된 예의 것을 함께 씁니다.
  item.lines 에는 잘된 예와 다른 선만 적습니다(key 로 바꿔 넣습니다).
- 거르개·지키기 예의 without 은 같은 봉에서 그 규칙만 끄고 다시 돌린 {fills, result} 입니다.

기법·거르개·지키기의 규칙을 바꾸면 다시 만들어 함께 저장합니다.
실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/build_principles_data.py
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from random import Random

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import numpy as np  # noqa: E402

from core.trading import engine, fills  # noqa: E402
from core.trading.config_schema import default_config, validate_config  # noqa: E402
from core.trading.filters import FILTERS  # noqa: E402
from core.trading.guards import GUARDS  # noqa: E402
from core.trading.indicators import SymbolCtx  # noqa: E402
from core.trading.methods.registry import METHODS  # noqa: E402
from core.trading.models import (STOP_CODES, AccountState, Bar, Bars, MarketDay, MarketView, SymbolView,  # noqa: E402
                                 Switch, day_number)

OUTPUT = os.path.join(PROJECT_ROOT, "api", "static", "trading", "principles-data.js")
CASH = 100_000.0
SYMBOL = "AAA"              # 엔진에 넣는 가짜 코드. 자료에는 나가지 않습니다
DAY_BARS = 78               # 미국 정규장 하루의 5분봉 수
TODAY = "2026-07-06"        # 지어낸 거래일(서머타임이라 한국 시각 22:30 에 시작)
NEXT_DAY = "2026-07-07"
KST = timezone(timedelta(hours=9))
OPS = {"<": "<", "<=": "≤", ">": ">", ">=": "≥", "==": "="}


# ---------------------------------------------------------------- 거래일과 지어낸 봉
def market_day(date: str) -> MarketDay:
    open_ts = int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp()) + 13 * 3600 + 1800
    return MarketDay("US", date, open_ts, open_ts + 23_400, open_ts + 23_400)


def weekdays(count: int, start: str) -> list[str]:
    out, day = [], datetime.fromisoformat(start)
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return out


def weekdays_before(count: int, before: str) -> list[str]:
    out, day = [], datetime.fromisoformat(before)
    while len(out) < count:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            out.append(day.strftime("%Y-%m-%d"))
    return out[::-1]


def path(points: list[tuple[int, float]], count: int) -> list[float]:
    """(봉 위치, 가격) 몇 개를 직선으로 이은 종가 목록."""
    out = []
    for i in range(count):
        left = max((p for p in points if p[0] <= i), default=points[0])
        right = min((p for p in points if p[0] >= i), default=points[-1])
        share = 0.0 if right[0] == left[0] else (i - left[0]) / (right[0] - left[0])
        out.append(left[1] + (right[1] - left[1]) * share)
    return out


def candles(points, count, seed, noise, wick, volume, loud=None, fixed=None) -> list[tuple]:
    """[(시, 고, 저, 종, 거래량)]. 시가는 직전 종가입니다.

    loud  : {위치: 거래량}, fixed : {위치: (시, 고, 저, 종)} — 그 봉만 모양을 정해 줍니다.
    """
    rng = Random(seed)
    rows, previous = [], points[0][1]
    for i, target in enumerate(path(points, count)):
        c = round(target + (rng.random() - 0.5) * noise, 2)
        o = round(previous, 2)
        h = round(max(o, c) * 1.0004 + rng.random() * wick, 2)
        l = round(min(o, c) * 0.9996 - rng.random() * wick, 2)
        v = float(int(volume * (0.8 + rng.random() * 0.4)))
        if fixed and i in fixed:
            o, h, l, c = fixed[i]
        if loud and i in loud:
            v = float(loud[i])
        rows.append((o, h, l, c, v))
        previous = c
    return rows


def to_bars(rows, stamps) -> Bars:
    """rows: [(시, 고, 저, 종, 거래량)], stamps: [(시작 시각, 거래일)]"""
    cols = list(zip(*rows))
    return Bars(np.array([t for t, _ in stamps], dtype=np.int64), *(np.array(col, dtype=float) for col in cols),
                np.array([day_number(d) for _, d in stamps], dtype=np.int32), "synthetic")


# ---------------------------------------------------------------- 설정
def make_cfg(method: str, filters_on=(), guards_on=(), filter_params=None, guard_params=None, method_params=None,
             off=()):
    """그 기법 하나만 켠 설정. 한 종목에 돈을 모두 쓰고, 손실 한도 때문에 장면이 끊기지 않게 최댓값으로 둡니다."""
    raw = default_config("paper", "US")
    raw.update(id="p_00000001", name="예시", created_at=0, symbols=[{"symbol": SYMBOL, "name": "예시 종목"}])
    raw["methods"][method]["on"] = True
    raw["methods"][method]["params"].update(method_params or {})
    for key in filters_on:
        raw["filters"][key]["on"] = True
    for key in guards_on:
        raw["guards"][key]["on"] = True
    for key in off:                 # 거르개나 지키기 이름. 처음부터 켜져 있는 것도 끕니다
        raw["filters" if key in raw["filters"] else "guards"][key]["on"] = False
    for key, value in (guard_params or {}).items():
        raw["guards"][key]["params"].update(value)
    raw["limits"].update(max_positions=1, position_pct=100, cash_reserve_pct=0, daily_loss_pct=20)
    cfg, errors = validate_config(raw)
    if errors:
        raise RuntimeError(str(errors))
    if filter_params:       # 화면에 실제 상품 이름이 나오지 않게, 검사한 뒤에 바꿔 넣습니다
        changed = dict(cfg.filters)
        for key, value in filter_params.items():
            changed[key] = Switch(changed[key].on, {**changed[key].params, **value})
        cfg = replace(cfg, filters=changed)
    return cfg


# ---------------------------------------------------------------- 모의 진행
class Scene:
    """예시 하나의 봉과, 판단에 필요한 것들."""

    def __init__(self, bars: Bars, days: list[MarketDay], first: int, count: int, unit: str, daily: Bars | None = None,
                 index: Bars | None = None):
        self.bars, self.days, self.first, self.count, self.unit = bars, days, first, count, unit
        self.daily, self.index = daily, index
        self.cache, self.daily_cache, self.index_cache = {}, {}, {}
        self.by_number = {day_number(d.date): d for d in days}

    def day_of(self, i: int) -> MarketDay:
        return self.by_number[int(self.bars.day[i])]

    def ctx(self, i: int) -> SymbolCtx:
        """i 번 봉까지 본 창(그 봉의 거래일 기준)."""
        return SymbolCtx(self.bars, i, self.day_of(i), self.cache)


def intraday_scene(rows, earlier_days=1, show=(0, DAY_BARS), earlier=None, daily_volume=1_500_000.0, index=None,
                   next_rows=()) -> Scene:
    """rows: 오늘 봉. earlier: 앞 거래일들의 봉(계산에만 씀). show: 화면에 보일 (시작, 끝) 위치.
    next_rows: 다음 거래일 아침 봉. 있으면 화면 끝에 이어 붙입니다."""
    dates = weekdays_before(earlier_days, TODAY) + [TODAY]
    if earlier is None:
        start = rows[0][0]
        earlier = candles([(0, start), (DAY_BARS * earlier_days - 1, start)], DAY_BARS * earlier_days, 7, 0.14, 0.08, 9000)
    every = earlier + rows
    stamps = [(market_day(date).open_ts + n * 300, date) for date in dates[:-1] for n in range(DAY_BARS)]
    stamps += [(market_day(TODAY).open_ts + n * 300, TODAY) for n in range(len(rows))]
    days = [market_day(date) for date in dates]
    if next_rows:
        days.append(market_day(NEXT_DAY))
        every = every + list(next_rows)
        stamps += [(days[-1].open_ts + n * 300, NEXT_DAY) for n in range(len(next_rows))]
    past = weekdays_before(30, TODAY)
    daily = to_bars([(100.0, 101.0, 99.0, 100.0, daily_volume)] * len(past), [(market_day(d).open_ts, d) for d in past])
    base = len(earlier)
    return Scene(to_bars(every, stamps), days, base + show[0], show[1] - show[0] + len(next_rows), "5분봉", daily, index)


def daily_scene(rows, first: int, index=None) -> Scene:
    """rows: 일봉 전체. first 앞은 계산에만 씁니다."""
    dates = weekdays(len(rows) + 1, "2025-01-06")
    days = [market_day(d) for d in dates]
    bars = to_bars(rows, [(days[n].open_ts, dates[n]) for n in range(len(rows))])
    return Scene(bars, days, first, len(rows) - first, "일봉", None, index)


def simulate(cfg, scene: Scene):
    """화면에 보일 봉마다 [체결 계산 → 그 봉까지 보고 판단].

    (단계 목록, 체결 목록, 마지막 상태, 봉마다 걸려 있던 주문과 손절가)를 돌려줍니다.
    """
    by_day = scene.unit == "일봉"
    uses_daily = by_day and METHODS[next(k for k, s in cfg.methods.items() if s.on)].spec.timeframe == "daily"
    cols = [getattr(scene.bars, k).tolist() for k in ("t", "o", "h", "l", "c", "v")]

    def view_after(i: int) -> MarketView:
        """i 번 봉이 끝난 뒤(다음 봉 직전)에 보는 모습."""
        if by_day:
            day = scene.days[i + 1]
            now = day.open_ts + 300
            seen = SymbolCtx(scene.bars, i, day, scene.cache)
            symbol = SymbolView(None if uses_daily else seen, seen, cols[4][i])
        else:
            day = scene.day_of(i)
            now = cols[0][i] + 300
            if i + 1 < len(cols[0]) and scene.day_of(i + 1).date != day.date:
                day = scene.day_of(i + 1)
                now = day.open_ts
            daily = SymbolCtx(scene.daily, len(scene.daily.t) - 1, day, scene.daily_cache)
            symbol = SymbolView(SymbolCtx(scene.bars, i, day, scene.cache), daily, cols[4][i])
        index = None
        if scene.index is not None:
            index = SymbolCtx(scene.index, len(scene.index.t) - 1, day, scene.index_cache)
        return MarketView(now, day, {SYMBOL: symbol}, index)

    state, steps, done, active = AccountState(CASH), [], [], []

    def judge(i: int):
        nonlocal state
        view = view_after(i)
        state = engine.begin_day(state, view)
        decision = engine.decide(cfg, view, state)
        state = engine.accept(state, decision)
        return decision

    judge(scene.first - 1)
    for offset in range(scene.count):
        i = scene.first + offset
        day = scene.day_of(i)
        active.append({order.side: order for order in state.pending.values()})
        opened = cols[1][i]
        if not by_day:
            opened = cols[1][next(n for n in range(len(cols[0])) if scene.bars.day[n] == scene.bars.day[i])]
        held = state.positions.get(SYMBOL)
        live_stop = held.stop_price if held else None
        state, new = fills.step_account(state, {SYMBOL: Bar(*(col[i] for col in cols))}, day, {SYMBOL: opened}, cfg.cost)
        for fill in new:
            if fill.side == "BUY":
                live_stop = fill.stop_price
        active[-1]["stop"] = live_stop
        done += [(offset, fill) for fill in new]
        decision = judge(i)
        steps.append((decision.symbols[0], state.positions.get(SYMBOL),
                      {order.side: order for order in state.pending.values()}, opened))
    return steps, done, state, active


# ---------------------------------------------------------------- 자료 모양으로 바꾸기
def scene_label(fill) -> str:
    if fill.side == "BUY":
        return "샀다"
    code = fill.reason_code
    if code == "STOP_LOSS":
        return "손절했다"
    if code == "METHOD_STOP":
        return "손절했다: 기법의 손절선"
    return {"TRAILING_STOP": "팔았다: 따라가는 손절", "TAKE_PROFIT": "팔았다: 익절", "FLATTEN": "팔았다: 장 마감 전 정리",
            "MAX_HOLD": "팔았다: 정한 날이 지남"}.get(code, "팔았다")


class Table:
    """겹치는 값은 한 번만 적고 번호로 가리킵니다."""

    def __init__(self):
        self.items, self.numbers = [], {}

    def add(self, key) -> int:
        if key not in self.numbers:
            self.numbers[key] = len(self.items)
            self.items.append(key)
        return self.numbers[key]


def left_out(group: str, check, featured: str | None) -> bool:
    """자료에 적지 않는 검사 줄."""
    if check.id == "price_positive" and check.ok:
        return True
    name = group.rsplit(":", 1)[-1]
    return group.startswith("filter:") and name != featured and FILTERS[name].spec.default_on and check.ok


def short(value):
    return None if value is None else round(value, 2)


def outcome(done, state, first_open: float, last_close: float) -> dict:
    """체결 목록과 결과 숫자."""
    equity = state.cash + sum(p.qty * last_close for p in state.positions.values())
    paid = sum(fill.fee + fill.tax for _, fill in done)
    return {"fills": [{"i": at, "side": fill.side.lower(), "price": fill.price, "reason": fill.reason} for at, fill in done],
            "result": {"profit_pct": round((equity / CASH - 1) * 100, 2),
                       "hold_pct": round((last_close / first_open - 1) * 100, 2),
                       "cost_pct": round(paid / CASH * 100, 2)}}


LABELS = {"FILTERED": "안 샀다: 거르개가 막음", "REBUY_BLOCKED": "안 샀다: 오늘은 다시 사지 않음"}


def example(cfg, scene: Scene, defs: Table, lines, sub=None, extra_scenes=(), featured=None, reasons=None,
            labels=tuple(LABELS), **head) -> dict:
    """lines: [(key, 이름, 함수(scene, i, 그 봉 동안 걸려 있던 주문들) -> 값)]"""
    steps, done, state, active = simulate(cfg, scene)
    reasons = Table() if reasons is None else reasons
    out_steps, scenes, told = [], [], set()
    for offset, (row, pos, orders, day_open) in enumerate(steps):
        checks = []
        for key, group in row.checks.items():
            for c in group:
                if not left_out(key, c, featured):
                    number = defs.add((c.label, OPS[c.op], c.unit))
                    checks.append([number, short(c.value), short(c.target), 1 if c.ok else 0])
        buy, sell = orders.get("BUY"), orders.get("SELL")
        price = None
        if buy is not None:
            price = buy.price
            if price is None:       # 돌파 주문은 넘어야 하는 가격을 보여 줍니다
                price = buy.trigger + (day_open if buy.trigger_base == "session_open" else 0.0)
                if buy.trigger_base == "session_open" and scene.unit == "일봉":
                    price = None    # 내일 시가를 아직 모릅니다
        out_steps.append({"s": row.status, "r": reasons.add(row.reason), "c": checks,
                          "v": {key: short(value) for key, value in (
                              ("buy", price), ("entry", pos.entry_price if pos else None),
                              ("target", sell.price if sell else None), ("stop", pos.stop_price if pos else None))
                              if value is not None}})
        for at, fill in done:
            if at == offset:
                scenes.append({"i": offset, "label": scene_label(fill)})
        label = LABELS.get(row.reason_code) if row.reason_code in labels else None
        if label and row.reason_code not in told and "장 마감 전 정리" not in row.reason:
            told.add(row.reason_code)
            scenes.append({"i": offset, "label": label})
    for offset, label in extra_scenes:
        scenes.append({"i": offset, "label": label})

    shown = range(scene.first, scene.first + scene.count)
    bars = []
    for offset, i in enumerate(shown):
        if scene.unit == "일봉":
            name = f"{offset + 1}일째"
        else:
            name = datetime.fromtimestamp(int(scene.bars.t[i]), KST).strftime("%H:%M")
            if scene.day_of(i).date == NEXT_DAY:
                name = "다음 날 " + name
        bars.append([name, *(float(getattr(scene.bars, k)[i]) for k in "ohlcv")])

    ran = outcome(done, state, bars[0][1], bars[-1][4])
    out = {**head, "unit": scene.unit, "bars": bars,
           "lines": [{"key": key, "name": name,
                      "values": [short(value(scene, i, active[n])) for n, i in enumerate(shown)]}
                     for key, name, value in lines],
           "sub": None, "reasons": reasons.items, "steps": out_steps,
           "fills": ran["fills"], "scenes": sorted(scenes, key=lambda s: s["i"]), "result": ran["result"]}
    if sub is not None:
        name, value, guide, note = sub
        out["sub"] = {"name": name, "values": [short(value(scene, i)) for i in shown], "guide": guide, "note": note}
    return out


def without_rule(cfg, scene: Scene) -> dict:
    """같은 봉에서 규칙 하나를 끈 설정(cfg)으로 다시 돌린 {fills, result}."""
    _, done, state, _ = simulate(cfg, scene)
    return outcome(done, state, float(scene.bars.o[scene.first]), float(scene.bars.c[scene.first + scene.count - 1]))


# ---------------------------------------------------------------- 화면에 그릴 선
def of_ctx(work):
    return lambda scene, i, orders: work(scene.ctx(i))


def scaled(value, ratio):
    return None if value is None else value * ratio


def vwap_lines(n_pct=1.0, m_pct=1.0):
    return [("vwap", "VWAP(거래량을 따진 평균)", of_ctx(lambda x: x.vwap())),
            ("buy", f"VWAP보다 {n_pct:g}% 낮은 가격", of_ctx(lambda x: scaled(x.vwap(), 1 - n_pct / 100))),
            ("sell", f"VWAP보다 {m_pct:g}% 높은 가격", of_ctx(lambda x: scaled(x.vwap(), 1 + m_pct / 100)))]


def band(x):
    mid, sd = x.sma(20), x.std(20)
    return None if mid is None else mid - 2.0 * sd


def range_line(part):
    """처음 30분(6봉)이 끝난 뒤부터의 범위 선."""
    def work(scene, i, orders):
        x = scene.ctx(i)
        day = scene.day_of(i)
        found = x.session_range(30, int(scene.bars.t[i]) + 300)
        if found is None or int(scene.bars.t[i]) < day.open_ts:
            return None
        return found[0] * 1.0005 if part == 0 else found[1]
    return work


def order_price(side):
    """그 봉 동안 걸려 있던 주문 가격."""
    return lambda scene, i, orders: orders[side].price if side in orders else None


def live_stop(scene, i, orders):
    return orders.get("stop")


def day_trigger(scene, i, orders):
    """변동성 돌파: 오늘 시가 + 어제 움직인 폭의 0.5배."""
    return float(scene.bars.o[i] + 0.5 * (scene.bars.h[i - 1] - scene.bars.l[i - 1]))


def rsi_sub(n, guide, note):
    return (f"RSI({n})", lambda scene, i: scene.ctx(i).rsi(n), guide, note)


def volume_sub(scene, i):
    x = scene.ctx(i)
    average = x.avg_volume(20)
    return x.v() / average if average else None


def macd_sub(scene, i):
    pair = scene.ctx(i).macd(12, 26, 9)
    return None if pair is None else pair[0] - pair[1]


# ---------------------------------------------------------------- 기법별 예시
def vwap_scenes():
    good = intraday_scene(candles(
        [(0, 100), (8, 100.5), (18, 98.0), (31, 101.9), (45, 98.1), (60, 101.8), (68, 100.4), (77, 100.6)],
        DAY_BARS, 11, 0.18, 0.12, 9000))
    bad = intraday_scene(candles(
        [(0, 100), (10, 99.7), (18, 98.3), (26, 98.6), (40, 95.4), (48, 96.0), (62, 93.3), (77, 92.2)],
        DAY_BARS, 12, 0.18, 0.12, 9000))
    return good, bad


def bollinger_scenes():
    # 평소에도 ±0.5 안팎으로 물결쳐 띠가 보이고, 가끔 급히 내렸다 돌아옵니다
    wave = [(0, 100), (4, 100.45), (9, 99.55), (14, 100.45), (17, 99.9), (19, 98.5), (20, 98.3), (21, 98.9), (25, 99.9),
            (28, 100.45), (33, 99.55), (37, 100.4), (39, 99.8), (41, 98.4), (42, 98.2), (43, 98.8), (47, 99.9), (50, 100.45),
            (54, 99.6), (58, 100.3), (63, 100.0), (77, 100.0)]
    earlier = candles([(n, 100.45 if n % 10 == 0 else 99.55) for n in range(0, DAY_BARS, 5)] + [(DAY_BARS - 1, 100)],
                      DAY_BARS, 23, 0.14, 0.08, 9000)
    good = intraday_scene(candles(wave, DAY_BARS, 21, 0.14, 0.08, 9000), show=(0, 64), earlier=earlier)
    bad = intraday_scene(candles(
        [(0, 100), (18, 100), (22, 98.4), (23, 98.2), (24, 98.9), (30, 97.0), (38, 94.8), (48, 93.9), (60, 92.4),
         (77, 91.0)], DAY_BARS, 22, 0.14, 0.08, 9000), show=(0, 64))
    return good, bad


def opening_scenes():
    good = intraday_scene(candles(
        [(0, 100), (2, 100.4), (4, 99.7), (6, 100.1), (10, 100.9), (30, 102.0), (38, 101.6), (60, 103.4), (77, 104.2)],
        DAY_BARS, 31, 0.14, 0.08, 9000))
    bad = intraday_scene(candles(
        [(0, 100), (2, 100.5), (4, 99.6), (6, 100.2), (9, 100.9), (11, 100.6), (18, 99.2), (40, 98.6), (60, 99.0),
         (77, 98.2)], DAY_BARS, 32, 0.12, 0.08, 9000), show=(0, 60))
    return good, bad


def volume_scenes():
    good = intraday_scene(candles(
        [(0, 100), (29, 100.1), (30, 100.9), (38, 102.2), (44, 102.0), (54, 103.9), (62, 103.0), (70, 102.4),
         (77, 102.6)], DAY_BARS, 41, 0.14, 0.08, 9000, loud={30: 34000, 31: 25000}), show=(0, 70))
    bad = intraday_scene(candles(
        [(0, 100.1), (1, 101.1), (2, 100.6), (8, 99.6), (20, 98.9), (40, 99.1), (60, 98.6), (77, 98.8)],
        DAY_BARS, 42, 0.12, 0.08, 9000, loud={0: 38000, 1: 46000, 2: 30000}), show=(0, 60))
    return good, bad


def pullback_scenes():
    def build(today, seed, start, slope_points, shown=DAY_BARS):
        earlier = candles(slope_points, DAY_BARS * 3, seed + 100, 0.16, 0.08, 9000)
        rows = candles(today, DAY_BARS, seed, 0.16, 0.08, 9000)
        return intraday_scene(rows, earlier_days=3, show=(0, shown), earlier=earlier)

    # 첫머리에 곧게 올라 평균선에서 멀어졌다가, 평균선까지 쉬고 다시 오릅니다
    good = build([(0, 100.9), (1, 101.2), (10, 102.8), (13, 102.3), (19, 101.5), (22, 102.0), (34, 103.8), (46, 104.6),
                  (54, 104.2), (66, 102.2), (77, 101.0)], 51, 100, [(0, 96.0), (233, 100)])
    bad = build([(0, 100), (7, 100.67), (14, 99.55), (21, 100.82), (28, 99.69), (35, 100.96), (42, 99.84),
                 (49, 101.11), (56, 99.98), (63, 101.25), (70, 100.13), (77, 101.4)], 54, 100,
                [(0, 98.6), (233, 100)], shown=64)
    return good, bad


def swing_scenes():
    good = daily_scene(candles(
        [(0, 100), (20, 100), (28, 107), (37, 97), (47, 108), (56, 97), (66, 108), (75, 98), (83, 106), (89, 101)],
        80, 61, 0.9, 0.8, 1_500_000, fixed={20: (100.6, 101.3, 100.4, 100.9)}), first=20)
    bad = daily_scene(candles(
        [(0, 100), (20, 100), (30, 108), (40, 113), (50, 112), (65, 123), (78, 127), (89, 134)],
        80, 62, 0.9, 0.8, 1_500_000, fixed={20: (100.6, 101.3, 100.4, 100.9)}), first=20)
    return good, bad


def ma_scenes():
    good = daily_scene(candles(
        [(0, 106), (60, 98), (90, 99), (97, 97.5), (112, 112), (118, 111), (132, 128), (142, 126.5), (160, 118), (184, 105)],
        183, 71, 0.9, 0.7, 1_500_000), first=90)
    bad = daily_scene(candles(
        [(0, 100), (75, 100), (90, 96), (102, 108), (116, 95), (130, 108), (144, 95), (158, 107), (169, 98)],
        156, 72, 0.8, 0.7, 1_500_000), first=92)
    return good, bad


def rsi2_scenes():
    # 완만하게 오르는 흐름에서 세 번 급히 내렸다 돌아옵니다
    good = daily_scene(candles(
        [(0, 84), (210, 100), (219, 101), (221, 96.8), (222, 96.4), (223, 101.6), (226, 102), (235, 102.8), (237, 98.6),
         (238, 98.2), (239, 103.4), (242, 103.8), (251, 104.6), (253, 100.4), (254, 100), (255, 105.4), (258, 105.6),
         (269, 105)], 270, 81, 0.3, 0.3, 1_500_000), first=210)
    bad = daily_scene(candles(
        [(0, 84), (210, 100), (232, 108), (235, 104.2), (238, 101), (244, 93), (252, 88), (262, 86), (269, 87)],
        270, 82, 0.5, 0.5, 1_500_000), first=210)
    return good, bad


def breakout_days(kinds, seed, start=100.0):
    """변동성 돌파용 일봉. 'go' 힘이 이어지는 날, 'gap' 그다음 높게 시작, 'fake' 넘었다가 내려온 날,
    'drop' 그다음 낮게 시작, 'calm' 조용한 날."""
    rng = Random(seed)
    rows, previous = [], start
    shapes = {"go": (0.1, 1.9, -0.3, 1.6), "gap": (0.9, 0.5, -1.3, -0.6), "fake": (0.0, 1.6, -0.8, 0.0), "quiet": (0.0, 0.3, -1.1, 0.0),
              "drop": (-0.4, 0.4, -0.9, -0.2), "calm": (0.0, 0.3, -1.1, -0.35)}
    for kind in kinds:
        gap, up, down, end = shapes[kind]
        o = previous + gap + (rng.random() - 0.5) * 0.2
        c = o + end + (rng.random() - 0.5) * 0.2
        h = max(o + up + rng.random() * 0.2, o * 1.0004, c * 1.0004)
        l = min(o + down - rng.random() * 0.2, o * 0.9996, c * 0.9996)
        rows.append((round(o, 2), round(h, 2), round(l, 2), round(c, 2), float(int(1_500_000 * (0.8 + rng.random() * 0.4)))))
        previous = c
    return rows


def volatility_scenes():
    lead = ["calm"] * 25
    rest = ["calm"] * 4
    good = lead + ["calm"] * 2 + (["go", "gap"] + rest) * 2 + ["fake", "drop"] + rest + (["go", "gap"] + rest) * 3
    bad = lead + ["quiet"] * 2 + (["fake", "drop"] + ["quiet"] * 4) * 6
    return (daily_scene(breakout_days(good[:65], 91), first=25),
            daily_scene(breakout_days(bad[:65], 92, start=120.0), first=25))


def new_high_scenes():
    good = daily_scene(candles(
        [(0, 100), (10, 97), (20, 100), (30, 96.5), (42, 99.5), (48, 98), (60, 108), (66, 106), (76, 120), (81, 118),
         (87, 126), (97, 116), (107, 114)], 108, 101, 0.8, 0.7, 1_500_000), first=42)
    bad = daily_scene(candles(
        [(0, 100), (12, 103), (24, 96), (34, 100), (44, 96), (54, 104), (66, 96.5), (76, 104.8), (88, 96.8), (98, 105.6),
         (110, 97), (119, 100)], 108, 102, 0.7, 0.6, 1_500_000), first=42)
    return good, bad


def macd_scenes():
    good = daily_scene(candles(
        [(0, 80), (128, 108), (142, 103), (166, 119), (172, 118.5), (186, 108), (199, 101)],
        196, 111, 0.6, 0.5, 1_500_000), first=134)
    bad = daily_scene(candles(
        [(0, 90), (125, 101), (134, 105), (142, 100.5), (150, 105.5), (158, 101), (166, 106), (174, 101.5), (182, 106.5),
         (190, 102), (199, 106)], 196, 112, 0.6, 0.5, 1_500_000), first=134)
    return good, bad


# ---------------------------------------------------------------- 기법 설명에 붙이는 수식과 그림 정보
def sma_line(key, name, n):
    return (key, name, of_ctx(lambda x: x.sma(n)))


METHOD_PLAN = {
    "vwap_reversion": dict(
        scenes=vwap_scenes,
        formula=["VWAP = (가격×거래량)의 합 ÷ 거래량의 합 (오늘 장 시작부터)", "살 가격 = VWAP × (1 − N%)",
                 "팔 가격 = VWAP × (1 + M%), 본전보다 낮으면 본전"],
        lines=vwap_lines(), sub=None,
        good=("잘된 예: 오르내린 날", "평균보다 1% 넘게 내려온 곳에서 사고, 평균 위로 돌아왔을 때 팔았습니다. 같은 일이 되풀이됐습니다."),
        bad=("안된 예: 하루 종일 내린 날", "싸 보여서 샀지만 평균으로 돌아오지 않고 더 내려 손절했습니다. 손절한 뒤에는 그날 다시 사지 않았습니다.")),
    "bollinger_reversion": dict(
        scenes=bollinger_scenes,
        formula=["가운데 선 = 최근 20봉 종가의 평균", "아래 띠 = 가운데 선 − 2 × 흔들리는 폭(표준편차)",
                 "살 때: 앞 봉은 아래 띠 밖, 지금 봉은 띠 안", "팔 가격 = 가운데 선, 본전보다 낮으면 본전"],
        lines=[sma_line("mid", "가운데 선(20봉 평균)", 20), ("low", "아래 띠", of_ctx(band))], sub=None,
        good=("잘된 예: 띠 밖에 나갔다가 돌아온 날", "갑자기 내려 띠 밖으로 나갔다가 안으로 돌아온 것을 보고 샀고, 가운데 선에서 팔았습니다."),
        bad=("안된 예: 띠를 타고 계속 내린 날", "띠 안으로 들어온 것처럼 보여 샀지만 다시 내려 손절했습니다.")),
    "opening_range": dict(
        scenes=opening_scenes,
        formula=["처음 범위 = 장 시작 뒤 30분의 가장 높은 가격과 가장 낮은 가격", "넘어야 하는 가격 = 범위의 높은 가격 × (1 + 0.05%)",
                 "살 수 있는 시간 = 범위가 정해진 뒤부터 장 시작 뒤 120분까지", "손절선 = 범위의 낮은 가격"],
        lines=[("top", "넘어야 하는 가격", range_line(0)), ("bottom", "처음 범위의 낮은 가격", range_line(1))], sub=None,
        good=("잘된 예: 한 방향으로 간 날", "처음 30분 범위를 넘을 때 샀고, 끝까지 올라 장이 끝나기 전 정리로 팔았습니다. 넘는 것을 확인하고 사므로 장 시작에 산 것보다는 덜 벌었습니다."),
        bad=("안된 예: 넘는 척하고 돌아온 날", "범위를 넘자마자 돌아와, 처음 범위의 낮은 가격에서 손해를 보고 팔았습니다.")),
    "volume_breakout": dict(
        scenes=volume_scenes,
        formula=["넘어야 하는 가격 = 지금 봉을 뺀 최근 20봉의 가장 높은 가격", "거래량 조건 = 지금 거래량 ≥ 최근 20봉 평균 × 2",
                 "팔 때: 종가 < 최근 10봉의 가장 낮은 가격"],
        lines=[("top", "최근 20봉 최고가", of_ctx(lambda x: x.highest(20))),
               ("bottom", "최근 10봉 최저가", of_ctx(lambda x: x.lowest(10)))],
        sub=("거래량이 평균의 몇 배인지", volume_sub, 2.0, "2배 이상이어야 삽니다."),
        good=("잘된 예: 거래량이 늘며 오른 날", "조용하던 가격이 거래량이 크게 늘며 최고가를 넘을 때 샀고, 오름이 꺾여 팔았습니다. 오름을 확인한 뒤에 사고팔아, 처음부터 들고 있던 것보다는 덜 벌었습니다."),
        bad=("안된 예: 장 시작 직후의 헛돌파", "장 시작에는 원래 거래량이 많습니다. 넘는 척하다가 내려가 손해를 보고 팔았습니다.")),
    "trend_pullback": dict(
        scenes=pullback_scenes,
        formula=["빠른 선 = 20봉 지수 평균, 느린 선 = 60봉 지수 평균",
                 "오르는 흐름 = 빠른 선이 느린 선 위이고 5봉 전보다 높음, 현재가는 VWAP 위",
                 "살 때: 빠른 선의 0.1% 위까지 내려왔다가, 빠른 선 이상에서 오른 봉으로 끝남", "팔 때: 종가 < 느린 선"],
        lines=[("fast", "빠른 평균선(20)", of_ctx(lambda x: x.ema(20))), ("slow", "느린 평균선(60)", of_ctx(lambda x: x.ema(60))),
               ("vwap", "VWAP", of_ctx(lambda x: x.vwap()))], sub=None,
        good=("잘된 예: 꾸준히 오른 날", "오르다가 빠른 평균선까지 쉬어 갈 때 샀고, 흐름이 꺾였을 때 팔았습니다."),
        bad=("안된 예: 방향 없이 흔들린 날", "오르는 줄 알고 샀다가 금방 내려 파는 일이 되풀이됐습니다.")),
    "swing_repeat": dict(
        scenes=swing_scenes,
        formula=["파는 가격 = 산 가격 × (1 + 5%)", "다시 사는 가격 = 판 가격 × (1 − 5%)", "손절가 = 산 가격 × (1 − 8%)"],
        lines=[("sell", "파는 가격", order_price("SELL")), ("buy", "사려고 걸어 둔 가격", order_price("BUY"))], sub=None,
        good=("잘된 예: 일정한 폭으로 오르내림", "5% 오르면 팔고 5% 내리면 다시 사기를 되풀이해, 그냥 들고 있는 것보다 나았습니다."),
        bad=("안된 예: 판 뒤 계속 오름", "한 번 팔고 나서 다시 살 가격까지 내려오지 않았습니다. 그냥 들고 있는 것보다 훨씬 덜 벌었습니다.")),
    "ma_trend": dict(
        scenes=ma_scenes,
        formula=["빠른 평균 = 20일 종가 평균, 느린 평균 = 60일 종가 평균", "살 때: 빠른 평균이 느린 평균을 위로 넘은 지 5일 안이고, 어제 종가가 빠른 평균 위",
                 "팔 때: 빠른 평균 < 느린 평균"],
        lines=[sma_line("fast", "빠른 평균(20일)", 20), sma_line("slow", "느린 평균(60일)", 60)], sub=None,
        good=("잘된 예: 길게 오른 흐름", "오르는 흐름이 시작될 때 사서 길게 들고 갔고, 흐름이 꺾이자 팔아 남은 하락은 피했습니다. 꼭대기가 아니라 꺾인 것을 확인한 뒤에 팝니다."),
        bad=("안된 예: 옆으로만 간 장", "평균선이 늦게 따라와, 높은 곳에서 사서 손절하는 일이 되풀이됐습니다.")),
    "rsi2_dip": dict(
        scenes=rsi2_scenes,
        formula=["큰 흐름 = 200일 종가 평균 위", "급한 하락 = 2일 RSI < 10", "팔 때: 종가 > 5일 평균"],
        lines=[sma_line("long", "200일 평균", 200), sma_line("short", "5일 평균", 5)],
        sub=rsi_sub(2, 10, "10보다 낮으면 급하게 내린 것으로 봅니다."),
        good=("잘된 예: 오르는 흐름의 잠깐 하락", "이틀 사이 급하게 내렸을 때 사서, 되돌아오자 곧 팔았습니다."),
        bad=("안된 예: 큰 하락의 시작", "잠깐 내린 것처럼 보여 샀지만 큰 하락의 처음이었습니다. 두 번 사서 두 번 다 8% 손절로 팔았습니다.")),
    "volatility_breakout": dict(
        scenes=volatility_scenes,
        formula=["어제 움직인 폭 = 어제 고가 − 어제 저가", "넘어야 하는 가격 = 오늘 시가 + 0.5 × 어제 움직인 폭", "다음 거래일 시작에 팝니다"],
        lines=[("top", "넘으면 사는 가격", day_trigger)], sub=None,
        good=("잘된 예: 힘이 다음 날까지 이어짐", "넘는 날 사서 다음 날 아침 더 높은 가격에 파는 일이 여러 번 됐습니다."),
        bad=("안된 예: 넘었다가 그날 다시 내려옴", "넘는 것을 보고 샀지만 곧 내려와 다음 날 손해로 팔았습니다. 사고팔 때마다 비용도 쌓였습니다.")),
    "new_high": dict(
        scenes=new_high_scenes,
        formula=["넘어야 하는 가격 = 최근 20일의 가장 높은 가격", "팔 때: 종가 < 그 전 10일의 가장 낮은 가격"],
        lines=[("top", "최근 20일 최고가", of_ctx(lambda x: x.highest(20))),
               ("bottom", "최근 10일 최저가", of_ctx(lambda x: x.lowest(10)))], sub=None,
        good=("잘된 예: 새 상승 흐름", "새로 높은 가격을 넘을 때 샀고, 크게 오른 뒤 흐름이 꺾여 팔았습니다."),
        bad=("안된 예: 오르내리기만 함", "넘는 순간이 늘 꼭대기 근처여서, 높은 곳에서 사고 낮은 곳에서 파는 일이 되풀이됐습니다.")),
    "macd_turn": dict(
        scenes=macd_scenes,
        formula=["MACD = 12일 지수 평균 − 26일 지수 평균", "평균선 = MACD의 9일 지수 평균",
                 "살 때: MACD가 평균선을 위로 넘고, 가격이 60일 평균 위"],
        lines=[sma_line("long", "60일 평균", 60)],
        sub=("MACD − 평균선", macd_sub, 0.0, "0 위로 넘으면 사고, 아래로 내려오면 팝니다."),
        good=("잘된 예: 내리다 돌아선 장", "내리던 가격이 돌아서는 앞부분에서 사서 오름을 탔고, 꺾일 때 팔아 내려가는 동안은 빠져 있었습니다."),
        bad=("안된 예: 짧게 오르내리는 장", "돌아선 줄 알고 사면 금방 다시 내려, 틀리는 일이 많았습니다.")),
}

VARIANTS = {"n": [0.5, 1, 2], "m": [0.5, 1, 2], "stop": [1, 3, 5]}


def only_changes(base: dict, made: dict) -> dict:
    """잘된 예와 다른 것만."""
    item = {k: made[k] for k in ("fills", "scenes", "result") if made[k] != base[k]}
    changed = [line for line, old in zip(made["lines"], base["lines"]) if line != old]
    if changed:
        item["lines"] = changed
    if made["steps"] != base["steps"]:
        item["steps"] = [{"s": new["s"], "r": new["r"], **{k: new[k] for k in ("c", "v") if new[k] != old[k]}}
                         for old, new in zip(base["steps"], made["steps"])]
    return item


def method_entry(method_id: str) -> dict:
    spec, plan = METHODS[method_id].spec, METHOD_PLAN[method_id]
    defs = Table()
    good, bad = plan["scenes"]()
    examples = []
    good_reasons = Table()          # 잘된 예의 문장 표는 variants 가 함께 씁니다
    for key, scene in (("good", good), ("bad", bad)):
        title, note = plan[key]
        extra = []
        if method_id == "swing_repeat" and key == "bad":
            extra = [(scene.count - 1, "기다렸다: 다시 살 가격까지 안 내려옴")]
        examples.append(example(make_cfg(method_id), scene, defs, plan["lines"], plan["sub"], extra,
                                reasons=good_reasons if key == "good" else None, id=key, title=title, note=note))

    variants = None
    if method_id == "vwap_reversion":
        items = {}
        for n in VARIANTS["n"]:
            for m in VARIANTS["m"]:
                for stop in VARIANTS["stop"]:
                    cfg = make_cfg(method_id, method_params={"n_pct": n, "m_pct": m}, guard_params={"stop_loss": {"pct": stop}})
                    made = example(cfg, good, defs, vwap_lines(n, m), reasons=good_reasons)
                    items[f"{n:g}|{m:g}|{stop:g}"] = only_changes(examples[0], made)
        variants = {**VARIANTS, "items": items}

    return {
        "id": method_id, "name": spec.name, "group": "hold" if spec.holds_overnight else "day",
        "summary": spec.summary, "how_buy": spec.how_buy, "how_sell": spec.how_sell, "good_when": spec.good_when,
        "bad_when": spec.bad_when, "formula": plan["formula"],
        "params": [{"key": p.key, "label": p.label, "kind": p.kind, "default": p.default_for("US"),
                    **({} if p.kind == "bool" else {"min": p.min, "max": p.max}), "unit": p.unit, "help": p.help}
                   for p in spec.params],
        "check_defs": [list(item) for item in defs.items], "examples": examples, "variants": variants,
    }


# ---------------------------------------------------------------- 거르개 예
def filter_adx():
    """한쪽으로 세게 내리는 날: VWAP 되돌림이 살 조건인데 추세가 너무 세서 사지 않음."""
    rows = candles([(0, 100), (5, 100.2), (8, 100.0), (22, 98.8), (39, 95.2)], 40, 19, 0.16, 0.14, 9000)
    scene = intraday_scene(rows, show=(0, 40))
    return "vwap_reversion", {"filters_on": ("adx",)}, scene, vwap_lines()[:2], (
        "추세 세기(ADX)", lambda s, i: s.ctx(i).adx(14), 25, "25 이상이면 되돌림을 노리지 않습니다.")


def filter_rsi():
    """급하게 올라 최고가를 넘었지만 과열이라 사지 않음."""
    rows = candles([(0, 100), (9, 100.1), (20, 103.2), (22, 103.6), (31, 100.4)], 32, 202, 0.08, 0.05, 9000,
                   loud={19: 30000, 20: 34000, 21: 38000})
    lines = [("top", "최근 20봉 최고가", of_ctx(lambda x: x.highest(20)))]
    return "volume_breakout", {"filters_on": ("rsi",)}, intraday_scene(rows, show=(0, 32)), lines, (
        "RSI(14)", lambda s, i: s.ctx(i).rsi(14), 75, "75보다 높으면 이미 너무 올랐다고 봅니다.")


def filter_market():
    """시장 전체가 내려가는 때: 살 조건이 돼도 사지 않음."""
    past = weekdays_before(60, TODAY)
    closes = path([(0, 110), (59, 96)], 60)
    index = to_bars([(c, c + 0.5, c - 0.5, c, 1_500_000.0) for c in closes], [(market_day(d).open_ts, d) for d in past])
    rows = candles([(0, 100), (8, 100.3), (18, 98.4), (31, 95.4)], 32, 203, 0.14, 0.08, 9000)
    extra = {"filters_on": ("market_trend",), "filter_params": {"market_trend": {"index": "예시 지수"}}}
    return "vwap_reversion", extra, intraday_scene(rows, show=(0, 32), index=index), vwap_lines()[:2], None


def filter_liquidity():
    """거래가 거의 없는 종목: 가격이 뚝뚝 튀고, 살 조건이 돼도 사지 않음."""
    rows = candles([(0, 100), (10, 100.4), (16, 98.2), (22, 98.8), (27, 96.6), (31, 95.8)], 32, 204, 1.0, 0.6, 120)
    scene = intraday_scene(rows, show=(0, 32), daily_volume=20_000.0)
    return "vwap_reversion", {}, scene, vwap_lines()[:2], None


def filter_edges():
    """장이 끝나기 직전에 살 조건이 된 날."""
    rows = candles([(0, 100), (40, 100.4), (73, 100.9), (74, 99.6), (75, 98.2), (77, 97.7)], 78, 205, 0.1, 0.06, 9000)
    return "vwap_reversion", {}, intraday_scene(rows, show=(46, 78)), vwap_lines()[:2], None


FILTER_PLAN = {
    "adx": (filter_adx, "세게 내리는 날", "살 가격까지 내려왔지만, 그 전에 내리는 힘이 기준을 넘어 사지 않았습니다. 가격은 계속 내렸습니다."),
    "rsi": (filter_rsi, "너무 급하게 오른 날", "거래량이 늘며 최고가를 넘었지만 이미 너무 올라 사지 않았습니다. 곧 내려왔습니다."),
    "market_trend": (filter_market, "시장 전체가 내려가는 때", "종목이 싸 보여도 시장 방향이 아래라 사지 않았습니다. 그 뒤 더 내렸습니다."),
    "liquidity": (filter_liquidity, "거래가 거의 없는 종목", "살 조건은 됐지만 거래되는 돈이 너무 적어 사지 않았습니다. 가격이 크게 튀었습니다."),
    "session_edges": (filter_edges, "장이 끝나기 직전", "살 조건은 됐지만 장이 곧 끝나 사지 않았습니다. 그대로 더 내리며 끝났습니다."),
}


# ---------------------------------------------------------------- 지키기 예
STOP_LINE = ("stop", "손절가", live_stop)


def guard_stop():
    rows = candles([(0, 100), (8, 99.8), (14, 98.7), (33, 93.5)], 34, 301, 0.1, 0.06, 9000)
    return "vwap_reversion", {}, intraday_scene(rows, show=(0, 34)), vwap_lines()[:2] + [STOP_LINE]


def guard_take_profit():
    rows = candles([(0, 100), (3, 100.3), (6, 100.0), (10, 100.8), (22, 106.8), (33, 100.6)], 34, 302, 0.1, 0.06, 9000)
    lines = [("top", "넘어야 하는 가격", range_line(0)), ("target", "익절 가격", order_price("SELL"))]
    return "opening_range", {"guards_on": ("take_profit",)}, intraday_scene(rows, show=(0, 34)), lines


def guard_trailing():
    rows = candles([(0, 100), (3, 100.3), (6, 100.0), (10, 100.8), (22, 103.8), (33, 100.2)], 34, 303, 0.1, 0.06, 9000)
    lines = [("top", "넘어야 하는 가격", range_line(0)), STOP_LINE]
    return "opening_range", {"guards_on": ("trailing",)}, intraday_scene(rows, show=(0, 34)), lines


def guard_max_hold():
    rows = candles([(0, 106), (60, 98), (90, 99), (100, 104), (119, 112)], 120, 304, 0.7, 0.6, 1_500_000)
    lines = [sma_line("fast", "빠른 평균(20일)", 20), sma_line("slow", "느린 평균(60일)", 60)]
    return "ma_trend", {"guards_on": ("max_hold",)}, daily_scene(rows, first=90), lines


def guard_flatten():
    rows = candles([(0, 100), (40, 100.5), (62, 100.6), (67, 99.0), (72, 99.3), (77, 99.1)], 78, 305, 0.1, 0.06, 9000)
    morning = candles([(0, 95.0), (11, 95.1)], 12, 315, 0.08, 0.05, 9000)
    return "vwap_reversion", {}, intraday_scene(rows, show=(58, 78), next_rows=morning), vwap_lines()[:2]


def guard_no_rebuy():
    rows = candles([(0, 100), (8, 99.8), (12, 98.6), (21, 95.2), (25, 96.0), (39, 90.6)], 40, 309, 0.1, 0.06, 9000)
    return "vwap_reversion", {}, intraday_scene(rows, show=(0, 40)), vwap_lines()[:2] + [STOP_LINE]


GUARD_PLAN = {
    "stop_loss": (guard_stop, "손절: 3% 내려 팔았다", "산 가격보다 3% 내리자 팔았습니다. 더 큰 손해를 피했습니다."),
    "take_profit": (guard_take_profit, "익절: 5% 올라 팔았다", "산 가격보다 5% 오른 곳에 걸어 둔 주문으로 팔았습니다."),
    "trailing": (guard_trailing, "따라가는 손절: 고점에서 내려 팔았다", "오른 만큼 손절가를 올려 두어, 내려올 때 이익을 남기고 팔았습니다."),
    "max_hold": (guard_max_hold, "오래 들고 있지 않기", "정한 거래일이 지나자 팔았습니다. 그 뒤에도 가격은 더 올랐습니다."),
    "flatten": (guard_flatten, "장 마감 전 정리", "장이 끝나기 전에 팔아 밤을 넘기지 않았습니다. 다음 날은 훨씬 낮은 가격에 시작했습니다."),
    "no_rebuy_after_stop": (guard_no_rebuy, "손절한 날 다시 사지 않기", "손절한 뒤 또 싸 보였지만 그날은 다시 사지 않았습니다."),
}


def without_note(kind: str, with_pct: float, without_pct: float) -> str:
    """규칙을 껐을 때의 결과를 숫자에서 만든 문장."""
    size = f"{abs(without_pct):.1f}"
    if kind == "filter":
        if without_pct < 0:
            return f"거르개가 없었다면 여기서 사서 {size}% 손해를 봤을 것입니다."
        return f"거르개가 없었다면 여기서 사서 {size}% 벌었을 것입니다. 좋은 기회를 놓치기도 합니다."
    if without_pct > with_pct:
        return f"이 규칙이 없었다면 {size}%까지 벌었을 것입니다. 오르는 흐름을 일찍 끊기도 합니다."
    if without_pct < 0:
        return f"이 규칙이 없었다면 {size}% 손해였을 것입니다."
    return f"이 규칙이 없었다면 이익이 {size}%에 그쳤을 것입니다."


def filter_entry(filter_id: str) -> dict:
    spec = FILTERS[filter_id].spec
    build, title, note = FILTER_PLAN[filter_id]
    method_id, extra, scene, lines, sub = build()
    off = dict(extra, filters_on=())
    skipped = without_rule(make_cfg(method_id, **off, off=(filter_id,)), scene)
    first_buy = next(fill["i"] for fill in skipped["fills"] if fill["side"] == "buy")
    note = f"{note} {without_note('filter', 0.0, skipped['result']['profit_pct'])}"
    defs = Table()
    made = example(make_cfg(method_id, **extra), scene, defs, lines, sub, [(first_buy, "거르개가 없었다면 여기서 샀다")],
                   featured=filter_id, labels=(), id="example", title=title, note=note)
    made["without"] = skipped
    return {"id": filter_id, "name": spec.name, "text": spec.summary, "check_defs": [list(d) for d in defs.items],
            "example": made}


def guard_entry(guard_id: str) -> dict:
    spec = GUARDS[guard_id]
    build, title, note = GUARD_PLAN[guard_id]
    method_id, extra, scene, lines = build()
    defs = Table()
    cfg = make_cfg(method_id, **extra)
    made = example(cfg, scene, defs, lines, labels=("REBUY_BLOCKED",), id="example", title=title, note=note)
    without_extra = dict(extra, guards_on=tuple(k for k in extra.get("guards_on", ()) if k != guard_id))
    skipped = without_rule(make_cfg(method_id, **without_extra, off=(guard_id,)), scene)
    made["note"] = f"{note} {without_note('guard', made['result']['profit_pct'], skipped['result']['profit_pct'])}"
    made["without"] = skipped
    return {"id": guard_id, "name": spec.name, "text": spec.summary, "check_defs": [list(d) for d in defs.items],
            "example": made}


ORDER = [
    {"title": "지금 장이 열려 있나", "text": "거래 시간이 아니면 아무 주문도 내지 않습니다."},
    {"title": "오늘 너무 많이 잃지 않았나", "text": "하루 손실 한도에 닿으면 걸어 둔 주문을 취소하고 가진 종목을 모두 팝니다."},
    {"title": "가진 종목부터 살피기", "text": "장 마감 전 정리와 보유 기간, 손절, 산 기법의 파는 조건과 익절 순서로 보고 팔지 정합니다."},
    {"title": "사면 안 되는 이유가 있나", "text": "시세를 믿을 수 없거나, 오늘 손절한 종목이면 사지 않습니다."},
    {"title": "기법의 살 조건과 거르개", "text": "켜 둔 기법을 우선순위대로 보고, 거르개까지 통과한 것만 후보가 됩니다."},
    {"title": "자리와 돈", "text": "들고 있을 수 있는 종목 수와 쓸 수 있는 돈 안에서 주문을 냅니다. 주문 횟수에도 상한이 있습니다."},
]


# ---------------------------------------------------------------- 파일 쓰기
def compact(value):
    """소수는 4자리까지, 소수점 아래가 없으면 정수로."""
    if isinstance(value, dict):
        return {k: compact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [compact(v) for v in value]
    if isinstance(value, float):
        value = round(value, 4)
        return int(value) if value == int(value) else value
    return value


def share_sentences(data: dict) -> dict:
    """판단 문장을 낱문장 번호로 바꿉니다. 같은 낱문장("보유 중입니다." 등)은 한 번만 적습니다."""
    table = Table()
    examples = [e for m in data["methods"] for e in m["examples"]]
    examples += [item["example"] for kind in ("filters", "guards") for item in data[kind]]
    def numbers(text: str) -> list[int]:
        parts = text.split(". ")
        return [table.add(part + "." if n < len(parts) - 1 else part) for n, part in enumerate(parts)]

    for made in examples:
        made["reasons"] = [numbers(reason) for reason in made["reasons"]]
    variants = [item for m in data["methods"] if m["variants"] for item in m["variants"]["items"].values()]
    skipped = [e["without"] for e in examples if "without" in e]
    for made in examples + variants + skipped:
        for fill in made.get("fills", ()):
            fill["reason"] = numbers(fill["reason"])
    data["sentences"] = table.items
    return data


def build_data() -> dict:
    return share_sentences(compact({
        "built_from": "engine-1",
        "order": ORDER,
        "methods": [method_entry(key) for key in METHODS],
        "filters": [filter_entry(key) for key in FILTERS],
        "guards": [guard_entry(key) for key in GUARDS],
    }))


def render(data: dict) -> str:
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return ("// scripts/build_principles_data.py 가 지어낸 가격으로 만든 파일입니다. 직접 고치지 않습니다.\n"
            f"window.PRINCIPLES_DATA = {body};\n")


def main() -> None:
    data = build_data()
    text = render(data)
    os.makedirs(os.path.dirname(OUTPUT), exist_ok=True)
    with open(OUTPUT, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"{OUTPUT}\n{len(text.encode('utf-8')) / 1024:.1f}KB")
    every = [(m["id"], e) for m in data["methods"] for e in m["examples"]]
    every += [(kind + ":" + item["id"], item["example"]) for kind in ("filters", "guards") for item in data[kind]]
    for name, ex in every:
        marks = ", ".join(f"{s['i']}:{s['label']}" for s in ex["scenes"])
        r = ex["result"]
        print(f"{name}/{ex['id']}  이익 {r['profit_pct']} 보유 {r['hold_pct']} 비용 {r['cost_pct']} 체결 {len(ex['fills'])}\n    {marks}")


if __name__ == "__main__":
    main()
