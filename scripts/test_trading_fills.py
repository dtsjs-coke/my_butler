"""
체결 규칙(core/trading/fills.py) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다. 설계 7.1장, 13장.

  1. 체결 규칙마다 한 가지씩  2. 비용과 본전  3. 계좌에 반영  4. 옛 백테스트 엔진과 같은 거래

[옛 엔진과의 비교] 옛 전략 S0_Current(core/vwap 의 운영 로직 재현)와 새 vwap_reversion 을 같은 봉에서 돌립니다.
맞춘 것
  - 끈 것: 거르개, 마감 정리, 손절 후 재매수 금지, 본전 규칙, 하루 손실 한도, 재주문 문턱, 주문 상한 (옛 엔진에 없음)
  - 수량: 돈의 1%만 쓰게 해 두 쪽 모두 항상 살 수 있게 하고, 시각·가격·이유만 비교 (수량 계산법이 일부러 다름)
  - 장이 열린 첫 봉: 옛 전략은 어제의 VWAP 으로 주문을 내지만 새 엔진은 내지 않음 → 옛 전략도 첫 봉에는 주문하지 않게 감쌈
  - 산 봉에서의 손절: 새 엔진에만 있음 → 걸린 주문의 손절 폭을 비워 끔 (1장에서 따로 확인)
  - 손절 비교 때 미끄러짐 0: 옛 전략은 미끄러지기 전 가격, 새 엔진은 실제로 산 가격을 기준으로 손절가를 계산함
  - 반올림: 정확히 반 센트인 값은 numpy 와 파이썬의 round 가 다름 → 옛 전략의 값도 운영 봇처럼 파이썬 실수로 바꿈
남는 차이(버퍼 > 0 일 때만): 시가가 이미 지정가를 넘어섰으면 새 엔진은 바로 체결로 봄(설계 7.1). 옛 엔진은 버퍼만큼 더 지나야 함.

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_fills.py
"""
import os
import sys
from dataclasses import replace

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import test_trading_engine as h  # noqa: E402  (네트워크 차단과 data/ 해시도 여기서 준비)
from core.trading import ledger  # noqa: E402
from core.trading.fills import breakeven_price, buy_cost, step_account, step_symbol  # noqa: E402
from core.trading.models import Bar, Cost  # noqa: E402

check, position, pending = h.check, h.position, h.pending
FREE = Cost()
BUFFER = Cost(limit_fill_buffer_pct=1.0)


def bar(o, hi, lo, c, v=100.0):
    return Bar(h.DAY.open_ts + 300, o, hi, lo, c, v)


def run(b, pos=None, orders=(), cost=FREE, day_open=100.0):
    return [(f.side, f.price, f.reason_code) for f in step_symbol(b, pos, list(orders), day_open, cost, "US")]


def test_selling():
    """1. 보유 중"""
    held = position(stop_price=97.0, stop_code="STOP_LOSS")
    limit = pending(side="SELL", price=103.0)
    market = pending(side="SELL", kind="market", price=None, reason_code="FLATTEN")
    check("거래량이 0이면 아무것도 체결하지 않음", run(bar(90, 110, 80, 100, 0), held, [market, limit]) == [])
    check("시장가는 시가", run(bar(99, 110, 80, 100), held, [market]) == [("SELL", 99, "FLATTEN")])
    check("손절가에 닿으면 손절가", run(bar(99, 100, 97, 98), held) == [("SELL", 97.0, "STOP_LOSS")])
    check("시가가 이미 손절가 아래면 시가", run(bar(95, 96, 94, 95), held) == [("SELL", 95, "STOP_LOSS")])
    check("지정가에 닿으면 지정가", run(bar(100, 103, 99, 102), held, [limit]) == [("SELL", 103.0, "METHOD_EXIT")])
    check("시가가 이미 지정가 이상이면 시가", run(bar(104, 105, 103, 104), held, [limit]) == [("SELL", 104, "METHOD_EXIT")])
    check("손절과 지정가가 함께 닿으면 손절", run(bar(100, 104, 96, 103), held, [limit]) == [("SELL", 97.0, "STOP_LOSS")])
    check("버퍼만큼 더 지나야 지정가 체결", run(bar(100, 104.02, 99, 102), held, [limit], BUFFER) == []
          and run(bar(100, 104.04, 99, 102), held, [limit], BUFFER) == [("SELL", 103.0, "METHOD_EXIT")])
    check("아무것도 닿지 않으면 그대로", run(bar(100, 102, 98, 101), held, [limit]) == [])
    check("손절가가 없으면 아무리 내려도 그대로", run(bar(50, 51, 40, 45), position()) == [])
    check("보유 중에는 매수 주문이 체결되지 않음", run(bar(98, 99, 97.5, 98), held, [pending(price=99.0)]) == [])


def test_buying():
    """1. 미보유"""
    limit = pending(price=99.0)
    check("지정가에 닿으면 지정가", run(bar(100, 101, 99, 100), orders=[limit]) == [("BUY", 99.0, "ENTRY")])
    check("시가가 이미 지정가 이하면 시가", run(bar(98, 99, 97, 98), orders=[limit]) == [("BUY", 98, "ENTRY")])
    check("닿지 않으면 그대로", run(bar(100, 101, 99.01, 100), orders=[limit]) == [])
    check("버퍼만큼 더 지나야 체결", run(bar(100, 101, 98.02, 100), orders=[limit], cost=BUFFER) == []
          and run(bar(100, 101, 98.0, 100), orders=[limit], cost=BUFFER) == [("BUY", 99.0, "ENTRY")])

    up = pending(kind="breakout", trigger=101.0, price=102.0, budget=5000)
    check("돌파: 기준가에 닿으면 기준가", run(bar(100, 101.5, 99, 101), orders=[up]) == [("BUY", 101.0, "ENTRY")])
    check("돌파: 시가가 기준가와 상한 사이면 시가", run(bar(101.5, 103, 101, 102), orders=[up]) == [("BUY", 101.5, "ENTRY")])
    check("돌파: 시가가 상한보다 높으면 상한까지 내려왔을 때만",
          run(bar(103, 104, 102, 103), orders=[up]) == [("BUY", 102.0, "ENTRY")]
          and run(bar(103, 104, 102.01, 103), orders=[up]) == [])
    check("돌파: 닿지 않으면 그대로", run(bar(100, 100.99, 99, 100), orders=[up]) == [])
    opened = pending(kind="breakout", trigger_base="session_open", trigger=1.0, price=None, cap_pct=1.0, budget=5000)
    check("돌파: 오늘 시가 + 값", run(bar(100, 102, 99, 101), orders=[opened], day_open=100.5) == [("BUY", 101.5, "ENTRY")])
    check("돌파: 오늘 시가를 모르면 체결하지 않음", run(bar(100, 200, 99, 101), orders=[opened], day_open=None) == [])
    tight = replace(opened, qty=10, budget=1010.0)
    fill = step_symbol(bar(200, 202, 199, 201), None, [tight], 200.0, FREE, "US")[0]
    check("돌파: 시가가 어림보다 비싸면 잡아 둔 돈 안에서 수량을 줄임", fill.qty == 5 and fill.qty * fill.price <= 1010, str(fill.qty))
    check("돌파: 1주도 못 사면 사지 않음", run(bar(200, 202, 199, 201), orders=[replace(tight, budget=150.0)], day_open=200.0) == [])

    safe = replace(limit, stop_pct=3.0)
    check("산 봉에서 손절가에 닿으면 바로 손절", run(bar(100, 101, 96.03, 97), orders=[safe])
          == [("BUY", 99.0, "ENTRY"), ("SELL", 96.03, "STOP_LOSS")])
    check("산 봉에서 닿지 않으면 보유", run(bar(100, 101, 96.04, 97), orders=[safe]) == [("BUY", 99.0, "ENTRY")])
    lined = replace(safe, method_stop=98.0)
    check("기법 손절선이 더 높으면 그것을 씀", run(bar(100, 101, 97.9, 99), orders=[lined])[-1] == ("SELL", 98.0, "METHOD_STOP"))
    gap = replace(safe, method_stop=98.0)
    check("기법 손절선보다 싸게 사면 산 가격보다 비싸게 판 것으로 치지 않음",
          run(bar(95, 99, 94, 98), orders=[gap]) == [("BUY", 95, "ENTRY"), ("SELL", 95, "METHOD_STOP")])
    check("산 봉의 익절은 인정하지 않음", len(run(bar(99, 150, 98.5, 149), orders=[safe])) == 1)


def test_words():
    """정한 가격과 다른 값에 체결됐으면 까닭을 붙임"""
    def reason(b, pos=None, orders=()):
        return step_symbol(b, pos, list(orders), 100.0, FREE, "US")[0].reason

    buy, sell = pending(price=99.0, reason="삽니다."), pending(side="SELL", price=105.0, reason="팝니다.")
    held = position(stop_price=97.0, stop_code="STOP_LOSS")
    check("정한 가격 그대로면 덧붙이지 않음", reason(bar(100, 101, 99, 100), orders=[buy]) == "삽니다."
          and reason(bar(100, 105, 99, 104), held, [sell]) == "팝니다."
          and reason(bar(98, 99, 96, 97), held) == "정한 손절 폭만큼 내려 팔았습니다.")
    check("더 싸게 산 까닭", reason(bar(98, 99, 97, 98), orders=[buy]) == "삽니다. 그때 가격이 더 낮아 그 가격에 샀습니다.")
    check("더 비싸게 판 까닭", reason(bar(107, 108, 106, 107), held, [sell]) == "팝니다. 그때 가격이 더 높아 그 가격에 팔았습니다.")
    check("손절선보다 낮게 팔린 까닭", reason(bar(94, 95, 93, 94), held)
          == "정한 손절 폭만큼 내려 팔았습니다. 가격이 손절선을 한 번에 지나쳐 그보다 낮은 가격에 팔렸습니다.")


def test_costs():
    """2. 비용과 본전"""
    cost = Cost(0.1, 0.1, 0.2, 0.05, 0.02)
    buy = step_symbol(bar(100, 101, 99, 100), None, [pending(price=99.5, qty=10)], 100.0, cost, "US")[0]
    check("매수는 미끄러짐만큼 비싸게, 수수료 따로", (buy.price, buy.fee, buy.tax) == (99.54975, 0.995498, 0.0), str(buy))
    sell = step_symbol(bar(100, 101, 99, 100), position(stop_price=99.5, stop_code="STOP_LOSS"), [], 100.0, cost, "US")[0]
    check("매도는 싸게, 수수료와 세금", (sell.price, sell.fee, sell.tax) == (99.45025, 0.994502, 1.989005), str(sell))
    check("주문할 때 잡는 돈 = 가장 비싸게 살 때", abs(buy_cost(10, 99.5, cost) - 10 * 99.5 * 1.0005 * 1.001) < 1e-9)
    for entry in (100.0, 7.31, 0.5123, 71_300.0):
        price = breakeven_price(entry, cost)
        spent, got = entry * 1.001, price * (1 - 0.003)
        step = 0.01 if entry >= 1 else 0.0001
        check(f"본전 가격({entry:g}): 손해가 아니고 한 칸만 낮아도 손해", got >= spent - 1e-9 and (price - step) * 0.997 < spent)


def test_account():
    """3. 계좌에 반영"""
    cost = Cost(0.1, 0.1, 0.2, 0.05, 0.02)
    day = h.DAY
    state = h.state_of(cash=10_000, orders=[pending(price=99.0, qty=10, stop_pct=3.0, placed=1), pending("BBB", price=50.0, placed=1)])
    bars = {"AAA": bar(100, 105, 98.9, 100.5), "BBB": bar(100, 101, 99, 100)}
    bought, fills = step_account(state, bars, day, {}, cost)
    held = bought.positions["AAA"]
    check("산 종목이 보유로 옮겨지고 주문은 사라짐", len(fills) == 1 and [o.symbol for o in bought.pending.values()] == ["BBB"]
          and held.entry_day == day.date and held.stop_price == h.round_price("US", held.entry_price * 0.97, "SELL"))
    check("산 봉의 고가는 최고가로 치지 않음", held.high_since_entry == 100.5)
    later, none = step_account(bought, {"AAA": Bar(day.open_ts + 600, 101, 103, 100, 102, 9)}, day, {}, cost)
    check("다음 봉부터 최고가와 봉 수를 셈", not none and later.positions["AAA"].high_since_entry == 103
          and later.positions["AAA"].bars_held == 1 and later.positions["AAA"].last_price == 102)
    sold, fills = step_account(later, {"AAA": Bar(day.open_ts + 900, 97, 97, 90, 95, 9)}, day, {}, cost)
    check("손절하면 오늘 손절한 종목과 마지막으로 판 기록이 남음", sold.stopped_today == {"AAA"} and "AAA" not in sold.positions
          and (sold.last_exit["AAA"].reason_code, sold.last_exit["AAA"].days_ago) == ("STOP_LOSS", 0))

    again = replace(sold, pending={"x": pending(price=99.0)})
    after_end, fills = step_account(again, {"AAA": Bar(day.trade_end_ts, 90, 90, 90, 90, 9)}, day, {}, cost)
    check("연속 거래가 끝난 뒤의 봉에서는 체결하지 않음", not fills)
    exits = h.state_of(positions=[position(stop_price=97.0, stop_code="STOP_LOSS")], orders=[pending(price=99.0, placed=2)])
    done, fills = step_account(exits, {"AAA": bar(98, 100, 96, 99)}, day, {}, cost)
    check("판 봉에서 다시 사지 않음", [f.side for f in fills] == ["SELL"] and not done.positions)

    # 마감 정리 주문을 냈는데 그 뒤로 거래가 없었던 날
    two = [h.market_day(d) for d in h.trading_dates(2)]
    first = [100.0] * 20 + [98.9] * 58
    rows = [h.flat_bars(two[0], first), h.flat_bars(two[1], [97.5] * 10)]
    joined = h.Bars(*(h.np.concatenate([getattr(r, k) for r in rows]) for k in ("t", "o", "h", "l", "c", "v", "day")), "synthetic")
    joined.v[74:78] = 0.0
    quiet = h.make_cfg(guards__stop_loss__on=False, **h.NO_FILTERS)
    _, done = h.simulate(quiet, {"AAA": joined}, two)
    sells = [(d, f.reason_code, f.ts == two[1].open_ts) for d, f in done if f.side == "SELL"]
    check("그날 못 판 시장가 매도는 다음 거래일 첫 봉 시가에 팖", sells == [(two[1].date, "FLATTEN", True)], str(done))

    days = [h.market_day(d) for d in h.trading_dates(6)]
    data = {"AAA": h.walk(1, days), "BBB": h.walk(2, days), "CCC": h.walk(4, days)}
    cfg = h.make_cfg(symbols=tuple(data), on=("vwap_reversion", "swing_repeat"), limits__max_positions=3,
                     limits__position_pct=100, limits__cash_reserve_pct=0, **h.LIVELY, **h.NO_FILTERS)
    state, done = h.simulate(cfg, data, days, cash=10_000.0)
    book = ledger.replay([{"ts": 0, "type": "open", "cash": 10_000}, *(ledger.fill_event(f, d) for d, f in done)])
    check("돈을 다 쓰는 계좌에서도 장부의 현금·보유와 같음", len(done) >= 10 and abs(book.cash - state.cash) < 1e-6
          and {s: (p.qty, p.entry_price, p.entry_day) for s, p in book.positions.items()}
          == {s: (p.qty, p.entry_price, p.entry_day) for s, p in state.positions.items()}, f"{len(done)}건, {book.cash} {state.cash}")
    check("체결 이름(ref)이 모두 다름", len({f.ref for _, f in done}) == len(done))


# ---------------------------------------------------------------------------
# 4. 옛 엔진과 비교
# ---------------------------------------------------------------------------
def old_trades(bars, params, stop, intrabar, cost):
    """옛 엔진의 거래 [(산 시각, 산 가격, 판 시각, 판 가격, 이유)] 와 끝까지 들고 있던 매수."""
    import pandas as pd
    from backtest.engine import CostModel, Decision, run_backtest
    from backtest.indicators import add_indicators
    from backtest.strategies import S0_Current

    class Old(S0_Current):
        def on_start(self, df, cost):
            super().on_start(df, cost)
            self._c, self._vwap, self._stdev = self._c.tolist(), self._vwap.tolist(), self._stdev.tolist()

        def decide(self, j, df, pos):
            pos.entry_raw = float(pos.entry_raw)
            if self._to_end[j] == 0:            # 다음 봉이 새 거래일의 첫 봉: 어제 VWAP 으로 주문하지 않음
                stopped = pos.is_long and self._c[j] <= round(pos.entry_raw * (1.0 - self.x / 100.0), 2)
                made = Decision(exit_market=True, note="STOP_LOSS_MKT") if stopped else Decision()
            elif params["use_band"]:
                made = self._band(j, pos)
            else:
                made = super().decide(j, df, pos)
            if pos.is_long and intrabar and not made.exit_market:
                made.stop_price = round(pos.entry_raw * (1.0 - self.x / 100.0), 2)
            return made

        def _band(self, j, pos):                # S0 에 없는 띠 방식: VwapStrategy.get_signals 와 같은 식
            c, vwap, width = self._c[j], self._vwap[j], params["sigma"] * self._stdev[j]
            if pos.is_long:
                if c <= round(pos.entry_raw * (1.0 - self.x / 100.0), 2):
                    return Decision(exit_market=True, note="STOP_LOSS_MKT")
                return Decision(sell_limit=round(vwap + width, 2)) if c >= vwap else Decision()
            return Decision(buy_limit=round(vwap - width, 2)) if c < vwap else Decision()

    df = pd.DataFrame({"time": pd.to_datetime(bars.t, unit="s"), "open": bars.o, "high": bars.h, "low": bars.l,
                       "close": bars.c, "volume": bars.v, "session_date": bars.day})
    model = CostModel(cost.fee_buy_pct * 2, cost.slippage_side_pct * 2, cost.limit_fill_buffer_pct)
    result = run_backtest(add_indicators(df), Old(params["n_pct"], params["m_pct"], stop or 99.0), model,
                          initial_equity=1e9, k_percent=1.0, warmup_bars=30)
    seconds = lambda ts: int(ts.timestamp())  # noqa: E731
    names = {"STOP_LOSS_MKT": "STOP_LOSS", "STOP": "STOP_LOSS", "LIMIT_SELL": "METHOD_EXIT", "DATA_END": "아직 보유"}
    return [(seconds(t.entry_time), t.entry_price,
             *((None, None) if t.exit_reason == "DATA_END" else (seconds(t.exit_time), t.exit_price)),
             names[t.exit_reason]) for t in result.trades]


def new_trades(bars, days, params, stop, intrabar, cost):
    cfg = h.make_cfg(guards__stop_loss__on=bool(stop), guards__flatten__on=False, guards__no_rebuy_after_stop__on=False,
                     limits__position_pct=1, limits__cash_reserve_pct=0, **h.NO_FILTERS)
    switch = cfg.methods["vwap_reversion"]
    cfg = replace(cfg, cost=cost,
                  methods={"vwap_reversion": replace(switch, params={**params, "no_loss_take_profit": False})},
                  limits=replace(cfg.limits, reprice_pct=0.0, reprice_min_sec=0, daily_loss_pct=1e9,
                                 orders_per_hour=10**9, orders_per_day=10**9))
    if stop:
        cfg = replace(cfg, guards={**cfg.guards, "stop_loss": replace(cfg.guards["stop_loss"], params={"pct": stop, "overnight_pct": stop})})

    def tweak(state):
        for key, order in state.pending.items():
            state.pending[key] = replace(order, stop_pct=None)      # 산 봉에서의 손절 끄기
        if not intrabar:                                            # 봉이 끝난 뒤에만 손절을 보는 옛 운영 방식
            for pos in state.positions.values():
                pos.stop_price = None

    _, done = h.simulate(cfg, {"AAA": bars}, days, cash=1e9, start=30, tweak=tweak)
    trades = []
    for _, f in done:
        if f.side == "BUY":
            trades.append((f.ts, f.price, None, None, "아직 보유"))
        else:
            trades[-1] = (*trades[-1][:2], f.ts, f.price, f.reason_code)
    return trades


def same_trade(a, b):
    """시각과 이유는 완전히, 가격은 0.00001 이내(장부의 6자리 반올림 몫)로 같은지."""
    return (a[0], a[2], a[4]) == (b[0], b[2], b[4]) and abs(a[1] - b[1]) < 1e-5 and (
        a[3] is b[3] if None in (a[3], b[3]) else abs(a[3] - b[3]) < 1e-5)


def test_same_as_old_engine():
    """4. 옛 백테스트 엔진과 같은 거래 (시각·가격·이유)"""
    base = {"n_pct": 0.5, "m_pct": 0.2, "use_band": False, "sigma": 1.5}
    band = {**base, "use_band": True}
    cases = [
        ("손절 없음, 수수료 0.1%·미끄러짐 0.05%", base, None, False, Cost(0.1, 0.1, 0, 0.05)),
        ("봉이 끝난 뒤 손절 1%", base, 1.0, False, Cost(0.1, 0.1)),
        ("봉 안에서 손절 1%", base, 1.0, True, Cost(0.1, 0.1)),
        ("흔들리는 폭으로 가격 정하기, 손절 1.5%", band, 1.5, True, Cost(0.1, 0.1)),
        ("손절 폭이 아주 좁을 때 0.3%", base, 0.3, True, Cost()),
    ]
    days = [h.market_day(d) for d in h.trading_dates(20)]
    markets = {seed: h.walk(seed, days) for seed in range(100, 108)}
    for label, params, stop, intrabar, cost in cases:
        total, stops, wrong = 0, 0, []
        for seed, bars in markets.items():
            old, new = old_trades(bars, params, stop, intrabar, cost), new_trades(bars, days, params, stop, intrabar, cost)
            total += len(old)
            stops += sum(t[4] == "STOP_LOSS" for t in old)
            if len(old) != len(new) or not all(map(same_trade, old, new)):
                first = next((pair for pair in zip(old, new) if not same_trade(*pair)), (len(old), len(new)))
                wrong.append((seed, first))
        check(f"{label}: 난수 8가지, 거래 {total}건(손절 {stops}건)이 모두 같음", not wrong and total > 100, str(wrong[:2]))

    # 버퍼가 있으면 '시가가 이미 지정가를 넘어선 봉'에서만 달라야 합니다
    cost, same, explained, unknown = Cost(0.1, 0.1, 0, 0, 0.05), 0, 0, []
    for seed, bars in markets.items():
        old, new = old_trades(bars, base, 1.0, True, cost), new_trades(bars, days, base, 1.0, True, cost)
        opens = {int(t): (o, hi, lo) for t, o, hi, lo in zip(bars.t, bars.o, bars.h, bars.l)}
        pair = next(((a, b) for a, b in zip(old, new) if not same_trade(a, b)), None)
        if pair is None and len(old) == len(new):
            same += 1
            continue
        a, b = pair
        when, price = (b[0], b[1]) if a[0] != b[0] or abs(a[1] - b[1]) > 1e-5 else (b[2], b[3])
        if when is not None and abs(opens[when][0] - price) < 1e-5:
            explained += 1                      # 새 엔진이 그 봉의 시가에 체결
        else:
            unknown.append((seed, a, b))
    print(f"      버퍼 0.05%: 완전히 같음 {same}가지, 첫 차이가 '시가에 바로 체결' 때문 {explained}가지")
    check("버퍼가 있을 때의 차이는 모두 설명됨(시가가 이미 지정가를 넘어선 봉)", not unknown, str(unknown[:2]))


if __name__ == "__main__":
    sys.exit(h.finish([test_selling, test_buying, test_words, test_costs, test_account, test_same_as_old_engine]))
