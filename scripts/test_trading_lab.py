"""
백테스트 계산(core/trading/lab: 정기 매수·사팔사팔·직접 찍기·간격표·결과 저장) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다.
설계 10장. 손으로 계산한 정답(D1~D5, S1~S5)을 그대로 넣고, 사팔사팔은 판단 엔진의 거래와 맞춰 봅니다.

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_lab.py
"""
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import replace
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 이 import 가 네트워크 차단과 운영 data/ 해시 확인을 함께 켭니다
from test_trading_engine import (NO_FILTERS, bars_of, check, finish, make_cfg, market_day, raises, simulate,  # noqa: E402
                                 trading_dates, walk)

from core.trading.lab import results  # noqa: E402
from core.trading.lab.dca import DcaPlan, run_dca  # noqa: E402
from core.trading.lab.metrics import LabError, compare_text, max_drawdown_pct, xirr  # noqa: E402
from core.trading.lab.swing import ManualPlan, SwingPlan, _check_work, run_grid, run_manual, run_swing  # noqa: E402
from core.trading.models import Cost, day_number  # noqa: E402


def near(a, b, tol=0.005):
    return a is not None and abs(a - b) <= tol


def daily(rows):
    """[(날짜, 종가)] 또는 [(날짜, 시, 고, 저, 종)] → 일봉"""
    out = []
    for row in rows:
        day, *prices = row
        o, h, l, c = prices * 4 if len(prices) == 1 else prices
        out.append((market_day(day).open_ts, o, h, l, c, 1000.0, day_number(day)))
    return bars_of(out)


def series(closes, start="2026-01-05"):
    return daily(list(zip(trading_dates(len(closes), start), closes)))


def error_paths(work):
    try:
        work()
    except LabError as e:
        return [x.path for x in e.errors]
    return None


def error_text(work):
    try:
        work()
    except LabError as e:
        return str(e)
    return ""


# ---------------------------------------------------------------------------
# 정기 매수
# ---------------------------------------------------------------------------
MONDAYS = [("2026-01-05", 10.0), ("2026-01-12", 20.0), ("2026-01-19", 10.0), ("2026-01-23", 20.0)]


def dca_plan(**more):
    values = dict(items=(("US", "AAA", 100),), start="2026-01-05", end="2026-01-23", currency="USD", amount=100.0,
                  schedule="weekly", weekday=0)
    values.update(more)
    return DcaPlan(**values)


def test_dca_examples():
    """D1·D2·D3 손으로 계산한 정기 매수"""
    out = run_dca(dca_plan(), {"AAA": daily(MONDAYS)}, {}, {})
    check("D1 25주, 넣은 돈 300, 평가 500, +66.67%",
          near(out["items"][0]["qty"], 25) and near(out["invested"], 300) and near(out["value"], 500)
          and near(out["return_pct"], 66.6667), str((out["items"], out["value"])))
    check("D1 한꺼번에 샀다면 30주·600", near(out["lump_sum"]["value"], 600))
    check("D1 첫 문장에 두 금액과 '덜 벌었습니다'", "$500.00" in out["headline"] and "$600.00" in out["headline"]
          and "$100.00 덜 벌었습니다" in out["headline"], out["headline"])
    check("D1 XIRR 은 90일 미만이라 비움", out["xirr_pct"] is None and any("90일" in n for n in out["notes"]))

    # 한꺼번에 샀다면: 나눠 산 쪽과 같은 비용을 냅니다. 10달러에 300달러어치, 마지막 20달러
    fee = run_dca(dca_plan(fee_buy_pct=1.0), {"AAA": daily(MONDAYS)}, {}, {})
    check("한꺼번에 샀을 때도 살 때 수수료를 뺌", near(fee["lump_sum"]["value"], 300 / 10.1 * 20), str(fee["lump_sum"]))
    won = dict(currency="KRW", amount=130_000.0)
    rate = {d: 1300.0 for d, _ in MONDAYS}
    plain = run_dca(dca_plan(**won), {"AAA": daily(MONDAYS)}, rate, {})
    change = run_dca(dca_plan(**won, fx_fee_pct=2.0), {"AAA": daily(MONDAYS)}, rate, {})
    check("한꺼번에 샀을 때도 환전 비용을 뺌", near(change["lump_sum"]["value"] / plain["lump_sum"]["value"], 0.98)
          and near(change["value"] / plain["value"], 0.98), str((plain["lump_sum"], change["lump_sum"])))

    out = run_dca(dca_plan(fractional=False),
                  {"AAA": daily([(d, 30.0) for d, _ in MONDAYS])}, {}, {})
    check("D2 정수 주 3·3·4주, 남은 돈 0", [b["qty"] for b in out["buys"]] == [3, 3, 4]
          and near(out["value"], 300), str(out["buys"]))

    plan = dca_plan(currency="KRW", amount=130_000, start="2026-01-05", end="2026-01-06", schedule="monthly",
                    weekday=None, monthday=5)
    out = run_dca(plan, {"AAA": daily([("2026-01-05", 10.0), ("2026-01-06", 12.0)])},
                  {"2026-01-05": 1300.0, "2026-01-06": 1400.0}, {})
    check("D3 평가 168,000원, 이익 38,000원", near(out["value"], 168_000) and near(out["profit"], 38_000))
    check("D3 주가 몫 26,000원 + 환율 몫 12,000원", near(out["price_profit"], 26_000) and near(out["fx_profit"], 12_000),
          str((out["price_profit"], out["fx_profit"])))


def test_dca_returns():
    """D4 XIRR, D5 최대 하락"""
    base = date(2026, 1, 1).toordinal()
    flows = [(date.fromordinal(base).isoformat(), -100.0), (date.fromordinal(base + 183).isoformat(), -100.0),
             (date.fromordinal(base + 365).isoformat(), 210.0)]
    rate = xirr(flows)
    npv = sum(a / (1 + rate / 100) ** ((date.fromisoformat(d).toordinal() - base) / 365) for d, a in flows)
    check("D4 XIRR 약 6.7%, 다시 계산하면 현재 가치 0", near(rate, 6.7, 0.1) and near(npv, 0, 1e-6), f"{rate} {npv}")

    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 80.0), ("2026-01-07", 80.0)])
    out = run_dca(dca_plan(start="2026-01-05", end="2026-01-06", schedule="daily", weekday=None), {"AAA": bars}, {}, {})
    check("D5 넣은 돈 때문에 가려지지 않고 −20%", near(out["max_drawdown_pct"], -20.0) and near(out["value"], 180),
          str(out["max_drawdown_pct"]))
    check("D5 식 확인", near(max_drawdown_pct([100, 180, 180], [100, 100, 0]), -20.0))

    # 매달 말일: 첫 정기 매수는 1/30. 한꺼번에 산 쪽은 1/5에 샀으므로 그사이 40% 내린 것도 겪습니다
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 60.0), ("2026-01-30", 60.0), ("2026-02-27", 66.0)])
    out = run_dca(dca_plan(end="2026-02-27", schedule="monthly", weekday=None, monthday=30), {"AAA": bars}, {}, {})
    check("한꺼번에 산 쪽의 최대 하락은 산 날부터(−40%)", near(out["lump_sum"]["max_drawdown_pct"], -40.0)
          and near(out["max_drawdown_pct"], 0.0), str((out["lump_sum"], out["max_drawdown_pct"])))
    check("곡선도 한꺼번에 산 날부터", [out["curve"][0][k] for k in ("d", "invested", "value")] == ["2026-01-05", 0, 0]
          and near(out["curve"][0]["lump_sum"], 100) and out["start"] == "2026-01-30", str(out["curve"][:2]))
    check("한쪽만 손해면 '뒤졌습니다'", compare_text("US", "나눠 산 쪽이", 90, 120, 100) == "나눠 산 쪽이 $30.00 뒤졌습니다."
          and compare_text("US", "나눠 산 쪽이", 110, 120, 100) == "나눠 산 쪽이 $10.00 덜 벌었습니다."
          and compare_text("US", "나눠 산 쪽이", 80, 90, 100) == "나눠 산 쪽이 $10.00 더 잃었습니다.")


def test_dca_calendar_and_money():
    """휴장일·말일·건너뛴 회차·배당·환율·수수료"""
    days = [d for d in trading_dates(75, "2026-01-05") if d != "2026-02-16"]
    bars = daily([(d, 10.0) for d in days])
    out = run_dca(dca_plan(end="2026-02-28", schedule="monthly", weekday=None, monthday=31), {"AAA": bars}, {}, {})
    bought = [b["date"] for b in out["buys"]]
    check("31일이 토요일이면 다음 거래일, 2월은 말일(28일)", bought[0] == "2026-02-02", str(bought))
    check("마지막 날 뒤로 밀린 회차는 건너뛰고 알림", len(bought) == 1 and any("건너뛰" in n for n in out["notes"]),
          str((bought, out["notes"])))
    out = run_dca(dca_plan(end="2026-03-13", schedule="monthly", weekday=None, monthday=16), {"AAA": bars}, {}, {})
    check("휴장일(2/16)은 다음 거래일", [b["date"] for b in out["buys"]] == ["2026-01-16", "2026-02-17"],
          str([b["date"] for b in out["buys"]]))

    bars = daily(MONDAYS)
    out = run_dca(dca_plan(), {"AAA": bars}, {}, {"AAA": [("2026-01-12", 1.0)]})
    check("배당: 전날까지 가진 10주 × 1 × (1−15%)", near(out["dividends"], 8.5) and near(out["value"], 508.5))
    check("배당이 있으면 배당 안내 없음", not any("배당 자료" in n for n in out["notes"]))
    again = run_dca(dca_plan(reinvest_dividends=True), {"AAA": bars}, {}, {"AAA": [("2026-01-12", 1.0)]})
    check("배당 다시 사기: 8.5 / 20 = 0.425주 더", near(again["items"][0]["qty"], 25.425, 1e-9)
          and near(again["value"], 508.5), str(again["items"][0]["qty"]))
    check("주가 + 환율 + 배당 − 비용 = 이익", near(again["price_profit"] + again["fx_profit"] + again["dividends"]
                                          - again["fees"], again["profit"], 1e-6) and near(again["fx_profit"], 0, 1e-6))

    out = run_dca(dca_plan(currency="KRW", amount=130_000, fee_buy_pct=0.1, fx_fee_pct=1.0),
                  {"AAA": bars}, {"2026-01-12": 1300.0}, {})
    check("환율이 없는 앞날은 첫 환율을 쓰고 알림", any("환율 자료가 없어" in n for n in out["notes"]))
    check("비용이 있어도 몫을 더하면 이익", near(out["price_profit"] + out["fx_profit"] + out["dividends"] - out["fees"],
                                      out["profit"], 1e-6) and near(out["fx_profit"], 0, 1e-6) and out["fees"] > 0)

    two = run_dca(dca_plan(currency="KRW", amount=100_000, items=(("US", "AAA", 50), ("KR", "005930", 50)),
                           schedule="daily", weekday=None, fractional=False),
                  {"AAA": bars, "005930": daily([("2026-01-05", 7000.0), ("2026-01-13", 7000.0)])},
                  {"2026-01-05": 1000.0}, {})
    check("여러 시장은 종목마다 자기 거래일에 삼", two["items"][0]["invested"] == 200_000
          and two["items"][1]["invested"] == 100_000 and near(two["value"] - two["invested"],
                                                              two["items"][0]["profit"], 1e-6))


def test_dca_market_fees():
    """수수료를 적지 않으면 그 종목 시장의 기본값"""
    days = [("2026-01-05", 100.0), ("2026-01-06", 100.0)]
    plan = dca_plan(items=(("US", "AAA", 50), ("KR", "100010", 50)), currency="KRW", amount=200_000, start=days[0][0],
                    end=days[1][0], schedule="monthly", weekday=None, monthday=5, fee_buy_pct=None, fee_sell_pct=None)
    prices, fx = {"AAA": daily(days), "100010": daily(days)}, {d: 1000.0 for d, _ in days}
    out = run_dca(plan, prices, fx, {"AAA": [], "100010": []})
    fees = {row["symbol"]: row["fees"] for row in out["items"]}
    check("살 때: 미국 0.1%, 국내 0.015%", near(fees["AAA"], 100_000 * (1 - 1 / 1.001)) and near(fees["100010"], 100_000 * (1 - 1 / 1.00015)),
          str(fees))
    values = {row["symbol"]: row["value"] for row in out["items"]}
    check("팔 때: 미국 0.1%, 국내는 세금까지 0.215%",
          near(out["value"] - out["value_if_sold"], values["AAA"] * 0.001 + values["100010"] * 0.00215, 1e-3))
    check("환전 비용을 0 으로 두면 알림", any("환전" in n for n in out["notes"])
          and not any("환전" in n for n in run_dca(replace(plan, fx_fee_pct=0.2), prices, fx, {"AAA": [], "100010": []})["notes"]))


def test_dca_inputs_and_limits():
    """정기 매수 입력 검사와 상한"""
    bars = {"AAA": daily(MONDAYS)}
    for label, more, path in (
            ("금액 NaN", {"amount": float("nan")}, "amount"), ("금액 0", {"amount": 0}, "amount"),
            ("모르는 주기", {"schedule": "yearly"}, "schedule"), ("요일 없음", {"weekday": None}, "weekday"),
            ("비율 합 90", {"items": (("US", "AAA", 90),)}, "items"),
            ("국내 종목인데 USD", {"items": (("KR", "005930", 100),)}, "currency"),
            ("날짜 모양", {"start": "2026/01/05"}, "start"), ("31년", {"start": "1990-01-01"}, "start"),
            ("수수료 범위", {"fee_buy_pct": 3.0}, "fee_buy_pct")):
        paths = error_paths(lambda: run_dca(dca_plan(**more), bars, {}, {}))
        check(f"거부: {label}", paths is not None and path in paths, str(paths))
    check("거부: 시세 없음", error_paths(lambda: run_dca(dca_plan(), {}, {}, {})) == ["prices.AAA"])
    check("거부: 가격 NaN", error_paths(lambda: run_dca(dca_plan(), {"AAA": series([1.0, float("nan")])}, {}, {}))
          == ["prices.AAA"])
    check("거부: 원화인데 환율 없음", error_paths(lambda: run_dca(dca_plan(currency="KRW"), bars, {}, {})) == ["fx"])

    days = trading_dates(4100, "2010-01-04")
    long = series([10.0] * 4100, "2010-01-04")
    plan = dca_plan(items=(("US", "AAA", 50), ("US", "BBB", 50)), start=days[0], end=days[-1], schedule="daily")
    text = error_text(lambda: run_dca(plan, {"AAA": long, "BBB": long}, {}, {}))
    check("8,000회 초과는 얼마로 줄일지 알려 줌", "8,000" in text and "일 이하" in text, text)


# ---------------------------------------------------------------------------
# 사팔사팔
# ---------------------------------------------------------------------------
def swing_plan(bars, **more):
    values = dict(market="US", symbol="AAA", start="2026-01-05", end="2026-12-31", qty=10.0, sell_up_pct=10.0,
                  buy_down_pct=10.0)
    values.update(more)
    return SwingPlan(**values)


def swing(closes, **more):
    bars = series(closes)
    return run_swing(swing_plan(bars, **more), bars)


def test_swing_examples():
    """S1~S5 손으로 계산한 사팔사팔"""
    out = swing([100, 110, 99, 110])
    rebuy = out["trades"][2]
    check("S1 다시 산 수량 11.111, 최종 1,222.22", near(rebuy["qty"], 11.111, 0.001) and near(out["final_value"], 1222.22))
    check("S1 그냥 보유 1,100, 차이 +122.22", near(out["hold_value"], 1100) and near(out["diff"], 122.22))
    check("S1 산·판 순서와 까닭 문장", [t["side"] for t in out["trades"]] == ["BUY", "SELL", "BUY", "SELL"]
          and out["trades"][1]["reason"] == "산 가격 $100.00보다 10% 오른 $110.00에 팔았습니다."
          and rebuy["reason"] == "판 가격 $110.00보다 10% 내린 $99.00에 다시 샀습니다.",
          str([t["reason"] for t in out["trades"]]))
    check("S1 회차 결과 문장", out["cycles"][0]["result"] == "보유보다 +$110.00"
          and out["cycles"][1]["result"] == "아직 다시 못 샀습니다", str(out["cycles"]))
    check("S1 첫 문장", "$1,222.22" in out["headline"] and "$122.22 더 벌었습니다" in out["headline"], out["headline"])
    check("S1 피한 내림 10주 × 11, 놓친 오름 0", near(out["avoided_fall"], 110) and out["missed_rise"] == 0,
          str((out["avoided_fall"], out["missed_rise"])))

    out = swing([100, 110, 130, 150])
    check("S2 최종 1,100, 보유 1,500, 차이 −400, 놓친 상승 400",
          near(out["final_value"], 1100) and near(out["hold_value"], 1500) and near(out["diff"], -400)
          and near(out["missed_rise"], 400) and out["avoided_fall"] == 0)
    check("S2 아직 못 삼, 덜 벌었다고 씀", out["cycles"][0]["result"] == "아직 다시 못 샀습니다" and out["state"] == "waiting"
          and "$400.00 덜 벌었습니다" in out["headline"] and "아직 다시 못 샀습니다" in out["headline"], out["headline"])
    check("S2 쉰 날", out["idle_days"] == 3 and out["cycles"][0]["idle_days"] == 2, str(out["idle_days"]))

    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 100.0, 111.0, 91.0, 100.0)])
    out = run_swing(swing_plan(bars, stop_loss_pct=8.0), bars)
    last = out["trades"][-1]
    check("S3 목표와 손절이 함께 닿으면 손절", last["code"] == "STOP_LOSS" and near(last["price"], 92.0)
          and "8% 내려" in last["reason"] and "손절" in last["reason"] and out["state"] == "ended", str(last))

    out = swing([100, 110, 99, 110], sell_ratio_pct=50.0)
    check("S4 5주 + 550÷99 = 10.556, 최종 1,161.11, 차이 +61.11",
          near(5 + out["trades"][2]["qty"], 10.556, 0.001) and near(out["final_value"], 1161.11)
          and near(out["diff"], 61.11), str((out["final_value"], out["trades"])))

    out = swing([100, 110, 99, 105], cost=Cost(0.1, 0.1))
    check("S5 다시 산 수량 11.0889, 최종 약 1,164.34, 보유 1,050",
          near(out["trades"][2]["qty"], 11.0889, 0.0001) and near(out["final_value"], 1164.34, 0.01)
          and near(out["hold_value"], 1050), str((out["final_value"], out["hold_value"])))
    check("S5 처음 산 비용은 양쪽에 똑같이", near(out["invested"], 1001))


def test_swing_rules():
    """갭·산 봉·판 봉·부동소수점·못 사고 오를 때·배당"""
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 115.0, 116.0, 114.0, 115.0),
                  ("2026-01-07", 95.0, 96.0, 94.0, 95.0)])
    out = run_swing(swing_plan(bars), bars)
    sell, buy = out["trades"][1], out["trades"][2]
    check("갭이면 시가에 팔고 까닭을 적음", sell["price"] == 115 and "시작 가격이 이미 더 높아 $115.00" in sell["reason"], sell["reason"])
    check("갭이면 시가에 사고 까닭을 적음", buy["price"] == 95 and "$103.50" in buy["reason"]
          and "시작 가격이 이미 더 낮아 $95.00" in buy["reason"], buy["reason"])

    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 110.0, 112.0, 90.0, 100.0),
                  ("2026-01-07", 99.0, 130.0, 99.0, 100.0)])
    out = run_swing(swing_plan(bars), bars)
    check("판 봉에서 다시 사지 않고, 산 봉에서 팔지 않음",
          [(t["date"], t["side"]) for t in out["trades"]] == [("2026-01-05", "BUY"), ("2026-01-06", "SELL"),
                                                             ("2026-01-07", "BUY")], str(out["trades"]))

    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 100.0, 110.0, 100.0, 105.0)])
    check("고가가 정확히 110 이면 팔림(100×1.1)", run_swing(swing_plan(bars), bars)["trades"][-1]["side"] == "SELL")
    out = swing([100, 110, 99], buy_down_pct=10.0)
    check("저가가 정확히 99 이면 다시 삼", [t["side"] for t in out["trades"]] == ["BUY", "SELL", "BUY"])
    out = swing([100, 92], stop_loss_pct=8.0)
    check("저가가 정확히 손절가이면 손절", out["trades"][-1]["code"] == "STOP_LOSS")
    out = swing([0.1, 0.1], qty=None, amount=0.3, fractional=False, start="2026-01-05")
    check("0.3 ÷ 0.1 은 3주", out["trades"][0]["qty"] == 3, str(out["trades"]))

    out = swing([100, 110, 112, 113, 114], runaway="days", runaway_value=2)
    check("N일 지나면 그날 마지막 값에 다시 삼", out["trades"][2]["date"] == "2026-01-08" and out["trades"][2]["price"] == 113
          and "2일이 지나" in out["trades"][2]["reason"], str(out["trades"]))
    check("더 비싸게 다시 산 회차는 보유보다 마이너스", out["cycles"][0]["result"] == "보유보다 −$30.00"
          and near(out["missed_rise"], 30), str(out["cycles"]))
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 110.0), ("2026-01-07", 112.0, 116.0, 98.0, 100.0)])
    out = run_swing(swing_plan(bars, runaway="above_pct", runaway_value=5), bars)
    check("같은 봉에서 오른 값과 내린 값에 모두 닿으면 비싼 쪽에 산 것으로", near(out["trades"][2]["price"], 115.5), str(out["trades"][2:]))
    out = swing([100, 110, 118], runaway="above_pct", runaway_value=5)
    check("판 가격보다 U% 오르면 따라 다시 삼", out["trades"][2]["price"] == 118 and "따라 다시 샀습니다" in out["trades"][2]["reason"],
          str(out["trades"]))

    out = swing([100, 110, 90, 90, 81], sell_up_pct=10, stop_loss_pct=8.0, after_stop="rebuy")
    check("손절 뒤 다시 사기: 손절한 값에서 B% 내리면",
          [t["code"] for t in out["trades"]] == ["ENTRY", "METHOD_EXIT", "ENTRY", "STOP_LOSS"], str(out["trades"]))
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 92.0), ("2026-01-07", 82.0)])
    out = run_swing(swing_plan(bars, stop_loss_pct=8.0, after_stop="rebuy"), bars)
    check("92 에 손절하고 82.80 아래에서 다시 삼", [t["side"] for t in out["trades"]] == ["BUY", "SELL", "BUY"]
          and out["cycles"][0]["filled"], str(out["trades"]))

    bars = series([100, 100, 100])
    out = run_swing(swing_plan(bars), bars, [("2026-01-06", 2.0)])
    check("배당은 전략과 보유에 같이", near(out["dividends"], 17.0) and near(out["final_value"], 1017)
          and near(out["hold_value"], 1017) and not any("배당 자료" in n for n in out["notes"]))
    out = run_swing(swing_plan(bars, reinvest_dividends=True), bars, [("2026-01-06", 2.0)])
    check("배당 다시 사기", near(out["qty"], 10.17, 1e-9) and near(out["final_value"], 1017)
          and near(out["hold_value"], 1017))
    check("배당을 받지 못하면 알림", any("받지 못해" in n for n in swing([100, 101])["notes"]))


def test_swing_dividend_reinvest():
    """배당으로 산 것이 매매 규칙을 흔들지 않음"""
    # 배당을 다시 산 뒤 계산 오차로 남은 돈이 다음 날 0주를 사면, 그 0주의 손절이 다시 살 기준 가격을 바꿉니다
    rule = dict(sell_up_pct=2.0, buy_down_pct=5.0, stop_loss_pct=8.0, after_stop="rebuy", reinvest_dividends=True,
                cost=Cost(0.0, 0.1, 0.0, 0.05, 0.02))
    bad = []
    for n in range(400):
        price = 40.0 + n * 0.37
        closes = [price, price * 0.99, price * 0.90, price * 0.90, price * 0.80]
        bars = series([round(c, 2) for c in closes])
        days = trading_dates(len(closes), "2026-01-05")
        out = run_swing(swing_plan(bars, qty=8.0 + n * 0.01, **rule), bars, [(days[1], round(price * 0.004, 4))])
        side = [(t["date"], t["code"]) for t in out["trades"]]
        if side != [(days[0], "ENTRY"), (days[1], "DIVIDEND"), (days[2], "STOP_LOSS"), (days[4], "ENTRY")] \
                or min(t["qty"] for t in out["trades"]) < 1e-3:
            bad.append((n, side))
    check("배당은 받은 날 한 번만 사고, 0주를 사거나 팔지 않음(400가지)", not bad, f"{len(bad)}건 {bad[:1]}")

    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 110.0), ("2026-01-07", 108.0), ("2026-01-08", 99.0),
                  ("2026-01-09", 100.0)])
    out = run_swing(swing_plan(bars, reinvest_dividends=True), bars, [("2026-01-06", 2.0)])
    side = [(t["date"][-2:], t["code"]) for t in out["trades"]]
    check("배당락일에 모두 팔았으면 현금으로 두었다가 다시 산 날에 삼",
          side == [("05", "ENTRY"), ("06", "METHOD_EXIT"), ("08", "ENTRY"), ("08", "DIVIDEND")], str(side))
    check("그냥 보유 쪽은 배당락일에 바로 삼", near(out["hold_value"], (10 + 17.0 / 110.0) * 100.0, 1e-6),
          str(out["hold_value"]))


def test_swing_inputs():
    """사팔사팔 입력 검사"""
    bars = series([100, 110, 99, 110])
    for label, more, path in (
            ("금액과 수량 둘 다", {"amount": 100.0}, "amount"), ("팔 폭 범위", {"sell_up_pct": 0.1}, "sell_up_pct"),
            ("팔 비율 범위", {"sell_ratio_pct": 5}, "sell_ratio_pct"),
            ("다시 살 폭 NaN", {"buy_down_pct": float("nan")}, "buy_down_pct"),
            ("모르는 방식", {"runaway": "x"}, "runaway"), ("기다릴 날 0", {"runaway": "days"}, "runaway_value"),
            ("처음 가격이 범위 밖", {"entry_price": 120.0}, "entry_price"),
            ("비용 범위", {"cost": Cost(3.0)}, "cost.fee_buy_pct"), ("종목 모양", {"symbol": "a b"}, "symbol")):
        paths = error_paths(lambda: run_swing(swing_plan(bars, **more), bars))
        check(f"거부: {label}", paths is not None and path in paths, str(paths))
    five = walk(1, [market_day(d) for d in trading_dates(61)])
    check("5분봉 60거래일 초과 거부", "60거래일" in error_text(lambda: run_swing(swing_plan(five, bar="5m"), five)))
    check("1주도 못 사면 알림", "1주 값" in error_text(
        lambda: run_swing(swing_plan(bars, qty=None, amount=5.0, fractional=False), bars)))


def test_manual():
    """직접 찍기"""
    bars = daily([("2026-01-05", 100.0, 101.0, 99.0, 100.0), ("2026-01-06", 108.0, 112.0, 107.0, 110.0),
                  ("2026-01-07", 99.0, 100.0, 98.0, 99.0)])

    def plan(actions, **more):
        return ManualPlan("US", "AAA", "2026-01-05", "2026-01-07", tuple(actions), amount=1000.0, **more)

    buy = {"date": "2026-01-05", "side": "BUY", "price": None, "ratio_pct": 100}
    sell = {"date": "2026-01-06", "side": "SELL", "price": 110.0, "ratio_pct": 100}
    again = {"date": "2026-01-07", "side": "BUY", "price": 99.0, "ratio_pct": 100}
    out = run_manual(plan([buy, sell, again]), bars)
    check("100에 사서 110에 팔고 99에 다시: 11.111주, 최종 1,100", near(out["qty"], 11.111, 0.001)
          and near(out["final_value"], 1100) and near(out["hold_value"], 990) and near(out["diff"], 110),
          str((out["qty"], out["final_value"], out["hold_value"])))
    check("까닭 문장", out["trades"][1]["reason"] == "직접 정한 $110.00에 팔았습니다.", str(out["trades"][1]))
    bad = {**sell, "price": 120.0}
    text = error_text(lambda: run_manual(plan([buy, bad]), bars))
    check("저가~고가 밖이면 가능한 범위를 알려 줌", "$107.00~$112.00" in text, text)
    check("첫 기록이 팔기면 거부", error_paths(lambda: run_manual(plan([sell]), bars)) == ["actions.0.side"])
    check("거래일이 아니면 거부", error_paths(lambda: run_manual(plan([{**buy, "date": "2026-01-04"}]), bars))
          in (["actions.0.date"],))
    check("201개 거부", error_paths(lambda: run_manual(plan([buy] * 201), bars)) == ["actions"])


def test_grid():
    """간격표와 앞·뒤 절반"""
    bars = series([100, 103, 98, 104, 97, 105, 110, 120, 130, 140])
    plan = swing_plan(bars)
    out = run_grid(plan, bars, (), [2.0, 10.0], [2.0, 5.0, 10.0])
    single = run_swing(replace(plan, sell_up_pct=10.0, buy_down_pct=5.0), bars)
    check("2×3 칸, 칸 값은 한 번 돌린 것과 같음", out["total_cells"] == 6 and len(out["cells"]) == 2
          and near(out["cells"][1][1]["diff"], single["diff"], 1e-9))
    check("앞 절반 1등이 뒤에서 몇 등", out["split"]["total_cells"] == 6 and 1 <= out["split"]["rank_in_second_half"] <= 6
          and "6칸 중" in out["split"]["text"])
    check("경고 문장", "앞으로도 좋다는 뜻이 아닙니다" in out["warning"])
    check("8개는 거부", error_paths(lambda: run_grid(plan, bars, (), [1.0] * 8, [2.0])) == ["ups"])
    long = series([100.0] * 5000, "2008-01-07")
    days = trading_dates(5000, "2008-01-07")
    big = swing_plan(long, start=days[0], end=days[-1])
    wide = [float(n) for n in range(1, 8)]
    ok = run_grid(big, long, (), wide, wide)
    check("49칸 × 5,000봉은 계산", ok["total_cells"] == 49)
    # 정상 입력(일봉 20년, 5분봉 60일)은 49칸까지도 상한 안이라, 상한 검사는 직접 부릅니다
    text = error_text(lambda: _check_work(6200, 49))
    check("상한 초과는 얼마로 줄일지 알려 줌", "48개 이하" in text and "6,122개 이하" in text, text)
    check("상한 이하는 통과", error_text(lambda: _check_work(6122, 49)) == "")


def manual_of(actions, days=3, **more):
    """1월 5일부터 사흘. 첫날 100, 둘째 날 107~112, 셋째 날 98~100."""
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 108.0, 112.0, 107.0, 110.0),
                  ("2026-01-07", 99.0, 100.0, 98.0, 99.0)])
    rows = tuple({"date": f"2026-01-0{d}", "side": s, "price": p, "ratio_pct": r} for d, s, p, r in actions)
    plan = ManualPlan("US", "AAA", "2026-01-05", "2026-01-07", rows, amount=10_000.0, **more)
    return run_manual(plan, bars, [])


def test_fix_calc():
    """고침 1~4: 마지막 값에 산 봉의 손절, 정수 주 일부 팔기, 직접 찍기 회차, 손절하고 끝낸 회차"""
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 110.0), ("2026-01-07", 112.0, 113.0, 100.0, 112.0)])
    out = run_swing(swing_plan(bars, runaway="days", runaway_value=1, stop_loss_pct=5.0), bars)
    check("1. 마지막 값에 산 봉은 사기 전 저가로 손절하지 않음",
          [t["code"] for t in out["trades"]] == ["ENTRY", "METHOD_EXIT", "ENTRY"], str(out["trades"]))
    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 110.0), ("2026-01-07", 105.0, 105.0, 90.0, 95.0)])
    out = run_swing(swing_plan(bars, runaway="days", runaway_value=1, stop_loss_pct=5.0), bars)
    check("1. 지정가로 산 봉의 손절은 그대로", out["trades"][-1]["code"] == "STOP_LOSS", str(out["trades"]))

    out = swing([100, 110], qty=5.0, fractional=False, sell_ratio_pct=10.0)
    check("2. 비율이 1주보다 작으면 1주만 팜", out["trades"][1]["qty"] == 1 and out["qty"] == 4, str(out["trades"]))
    check("2. 정수 주는 실제 수량으로 씀", out["trades"][1]["reason"].endswith("가진 5주 가운데 1주를 팔았습니다."),
          out["trades"][1]["reason"])
    out = swing([100, 110], qty=1.0, fractional=False, sell_ratio_pct=10.0)
    check("2. 1주만 가졌으면 그 1주", out["trades"][1]["qty"] == 1 and out["qty"] == 0, str(out["trades"]))
    out = swing([100, 110], sell_ratio_pct=50.0)
    check("2. 소수점 매수는 비율로 씀", out["trades"][1]["reason"].endswith("가진 수량의 50%를 팔았습니다."))

    buy = (5, "BUY", None, 100)
    out = manual_of([buy, (6, "SELL", 110.0, 100), (7, "BUY", 99.0, 9)])
    rows = [(round(c["qty"], 6), c["filled"]) for c in out["cycles"]]
    check("3. 10주만 다시 사면 10주만 짝지음", rows == [(10, True), (90, False)]
          and near(out["cycles"][0]["profit"], 110) and out["cycles"][1]["result"] == "아직 다시 못 샀습니다", str(out["cycles"]))

    out = manual_of([buy, (6, "SELL", 110.0, 50), (6, "SELL", 112.0, 50), (7, "BUY", 99.0, 990 / 8300 * 100)],
                    cost=Cost(0.0, 0.1))
    rows = [(round(c["qty"], 4), c["sell_price"], c["filled"]) for c in out["cycles"]]
    sold = sum(t["qty"] for t in out["trades"] if t["side"] == "SELL")
    check("3. 먼저 판 것부터, 순서는 [다시 산 것, 남은 것, 뒤에 판 것]",
          [r[1:] for r in rows] == [(110, True), (110, False), (112, False)]
          and near(sum(c["qty"] for c in out["cycles"]), sold, 1e-9), str(rows))
    check("3. 판 비용은 수량대로 나눔", near(out["cycles"][0]["cost"] + out["cycles"][1]["cost"], 50 * 110 * 0.001, 1e-9)
          and near(out["cycles"][0]["cost"] / out["cycles"][0]["qty"], out["cycles"][1]["cost"] / out["cycles"][1]["qty"],
                   1e-9), str(out["cycles"]))

    out = manual_of([(5, "BUY", None, 50), (6, "SELL", 110.0, 20), (7, "BUY", 99.0, 50)], cost=Cost(0.1))
    bought = out["trades"][-1]["qty"]
    fee = bought * 99 * 0.001
    check("3. 더 산 몫은 회차에 넣지 않고 수수료는 짝지은 만큼", len(out["cycles"]) == 1 and near(out["cycles"][0]["qty"], 10, 0.02)
          and bought > 30 and near(out["cycles"][0]["cost"], fee * out["cycles"][0]["qty"] / bought, 1e-6),
          str((bought, out["cycles"])))

    out = manual_of([buy, (6, "SELL", 110.0, 100), (7, "BUY", 99.0, 9), (7, "BUY", 100.0, 100)])
    check("3. 남은 현금을 모두 쓰면 남은 회차도 끝남", all(c["filled"] for c in out["cycles"]) and len(out["cycles"]) == 2
          and out["state"] == "holding", str(out["cycles"]))

    bars = daily([("2026-01-05", 100.0), ("2026-01-06", 110.0), ("2026-01-07", 90.0)])
    out = run_swing(swing_plan(bars, sell_ratio_pct=50.0, stop_loss_pct=8.0), bars)
    check("4. 손절하고 끝내면 못 산 회차 모두 같은 문장", out["state"] == "ended" and len(out["cycles"]) == 2
          and [c["result"] for c in out["cycles"]] == ["손절하고 끝냈습니다"] * 2, str(out["cycles"]))


def test_fix_notes():
    """고침 5~12: 안내 문장"""
    def has(out, text):
        return any(text in n for n in out["notes"])

    rising = series([100, 103, 110, 120, 130, 140, 150, 160])
    out = run_grid(swing_plan(rising), rising, [], [2.0, 10.0], [5.0])
    check("5. 나은 칸이 없으면 없다고 말함", out["headline"].startswith("어느 칸도 그냥 들고 있는 것보다 낫지 않았습니다. "
          "가장 덜 뒤진 칸은 팔 폭 10%, 다시 살 폭 5%로 −") and "제일 좋은 칸은" not in out["headline"], out["headline"])
    falling = series([100, 99, 98, 97, 96])
    out = run_grid(swing_plan(falling), falling, [], [10.0], [5.0])
    check("5. 한 번도 팔지 않아 같으면 뒤 문장은 뺌", out["headline"].startswith("어느 칸도 그냥 들고 있는 것보다 낫지 않았습니다.")
          and "가장 덜 뒤진" not in out["headline"], out["headline"])
    waves = series([100, 110, 99, 110, 99, 100])
    out = run_grid(swing_plan(waves), waves, [], [10.0], [10.0])
    check("5. 나은 칸이 있으면 '들고 있었을 때보다'", "그냥 들고 있었을 때보다 +" in out["headline"], out["headline"])

    bars = series([100, 101, 102, 103])
    lost = "받지 못해 배당은 0으로"
    plan = swing_plan(bars)
    check("6. 사팔사팔: None 은 알리고 빈 목록은 조용히", has(run_swing(plan, bars, None), lost)
          and not has(run_swing(plan, bars, []), "배당"))
    check("6. 간격표도 같음", has(run_grid(plan, bars, ups=[5.0], downs=[5.0]), lost)
          and not has(run_grid(plan, bars, [], [5.0], [5.0]), "배당"))
    manual = ManualPlan("US", "AAA", "2026-01-05", "2026-01-08",
                        ({"date": "2026-01-05", "side": "BUY", "price": None, "ratio_pct": 100},), amount=1000.0)
    check("6. 직접 찍기도 같음", has(run_manual(manual, bars), lost) and not has(run_manual(manual, bars, []), "배당"))
    mon = {"AAA": daily(MONDAYS)}
    check("6. 정기 매수: 칸이 없거나 None 이면 종목 이름과 함께", has(run_dca(dca_plan(), mon, {}, {}), "AAA: 배당 자료를 받지 못해")
          and has(run_dca(dca_plan(), mon, {}, {"AAA": None}), "AAA: 배당 자료를 받지 못해")
          and not has(run_dca(dca_plan(), mon, {}, {"AAA": []}), "배당"))

    daily_note = "일봉으로는 하루 안에서 오르내린 순서를 알 수 없어"
    five = walk(1, [market_day(d) for d in trading_dates(5)])
    five_plan = swing_plan(five, bar="5m")
    check("7. 일봉 사팔사팔·간격표에만 안내", has(run_swing(plan, bars), daily_note)
          and has(run_grid(plan, bars, [], [5.0], [5.0]), daily_note) and not has(run_swing(five_plan, five), daily_note)
          and not has(run_grid(five_plan, five, [], [5.0], [5.0]), daily_note)
          and not has(run_manual(manual, bars, []), daily_note))

    early = "AAA 시세는 2026-01-08까지만 있어 그날 값으로 계산했습니다."
    check("8. 시세가 일찍 끝나면 알림", has(run_swing(plan, bars), early)
          and not has(run_swing(swing_plan(bars, end="2026-01-15"), bars), "까지만"))
    check("8. 정기 매수도 종목마다", has(run_dca(dca_plan(end="2026-03-31"), mon, {}, {}),
                                 "AAA 시세는 2026-01-23까지만"))
    check("9. 시작일에 시세가 없으면", has(run_swing(swing_plan(bars, start="2026-01-03"), bars),
                                 "시작일에는 시세가 없어 2026-01-05에 시작했습니다."))

    jump = series([1.0] * 80 + [1000.0])
    last = trading_dates(81)[-1]
    out = run_dca(dca_plan(end=last, schedule="daily", weekday=None), {"AAA": jump}, {}, {"AAA": []})
    check("10. 연 수익률이 범위 밖이면 알림", out["xirr_pct"] is None and has(out, "너무 커서 보여 주지 않습니다"),
          str((out["xirr_pct"], out["notes"])))

    out = run_dca(dca_plan(), mon, {}, {})
    check("11. 마지막 날짜로 말함", "마지막 날(2026-01-23) 평가액 $500.00" in out["headline"]
          and "지금 평가액" not in out["headline"], out["headline"])
    check("11. 한꺼번에 산 날", out["lump_sum"]["note"] == "2026-01-05에 모두 샀다고 본 값입니다. 처음부터 그 돈이 다 있었어야 가능합니다.",
          out["lump_sum"]["note"])

    split = "그 뒤 주식 분할이 있었다면 지금 기준으로 바꾼 가격입니다."
    check("12. 처음 산 가격 오류에 분할 안내",
          error_text(lambda: run_swing(swing_plan(bars, entry_price=500.0), bars)).endswith(split))
    check("12. 직접 찍기 가격 오류에도", error_text(lambda: manual_of([(5, "BUY", 500.0, 100)])).endswith(split))


def test_engine_match():
    """'전부 팔기·계속 기다리기'는 swing_repeat 기법의 판단 엔진 거래와 같음"""
    # 일부러 다른 점: 처음 사는 값(시험은 첫날 마지막 값, 엔진은 다음 봉 지정가)은 첫날을 100 고정으로 맞추고,
    # 수량(엔진은 지정가로, 시험은 체결가로 계산)은 첫 매수만 견줍니다.
    days = [market_day(d) for d in trading_dates(30)]
    sells = stops = 0
    for seed in (3, 7, 11, 19):
        moving = walk(seed, days[1:], vol=0.004)
        rows = [(days[0].open_ts + n * 300, 100.0, 100.0, 100.0, 100.0, 1000.0, day_number(days[0].date))
                for n in range(2)]
        rows += list(zip(*(getattr(moving, k).tolist() for k in ("t", "o", "h", "l", "c", "v", "day"))))
        bars = bars_of(rows)
        for label, stop in (("손절 없음", None), ("손절 3% 뒤 다시 사기", 3.0)):
            raw_cost = {"fee_buy_pct": 0.1, "fee_sell_pct": 0.1, "tax_sell_pct": 0.0, "slippage_side_pct": 0.025,
                        "limit_fill_buffer_pct": 0.02}
            cfg = make_cfg(on=("swing_repeat",), cost=raw_cost, methods__swing_repeat__params__up_pct=1.5,
                           methods__swing_repeat__params__down_pct=1.5, methods__swing_repeat__params__chase_pct=0.0,
                           limits__position_pct=100, limits__cash_reserve_pct=0, limits__daily_loss_pct=20,
                           limits__orders_per_hour=60, limits__orders_per_day=200,
                           guards__stop_loss__on=stop is not None,
                           guards__stop_loss__params__overnight_pct=stop or 8.0, **NO_FILTERS)
            _, done = simulate(cfg, {"AAA": bars}, days, cash=100_000.0)
            plan = SwingPlan("US", "AAA", days[0].date, days[-1].date, bar="5m", amount=100_000.0, fractional=False,
                             sell_up_pct=1.5, buy_down_pct=1.5, stop_loss_pct=stop, after_stop="rebuy",
                             cost=Cost(**raw_cost))
            out = run_swing(plan, bars)
            engine_side = [(f.ts, f.side, round(f.price, 4), f.reason_code) for _, f in done]
            lab_side = [(t["ts"], t["side"], round(t["price"], 4), t["code"]) for t in out["trades"]]
            # 첫 매수는 시각만 다릅니다(엔진은 둘째 봉 시가, 시험은 첫날 마지막 값. 둘 다 100)
            engine_side[:1] = [(None,) + engine_side[0][1:]] if engine_side else []
            lab_side[:1] = [(None,) + lab_side[0][1:]]
            different = [(a, b) for a, b in zip(engine_side, lab_side) if a != b][:3]
            check(f"시드 {seed}, {label}: 거래 {len(engine_side)}건이 같음", engine_side == lab_side,
                  f"{len(engine_side)} vs {len(lab_side)} {different}")
            sells += sum(1 for _, f in done if f.side == "SELL")
            stops += sum(1 for _, f in done if f.reason_code == "STOP_LOSS")
    check("견준 거래에 판 것과 손절이 충분히 있음", sells >= 20 and stops >= 3, f"판 {sells}, 손절 {stops}")


# ---------------------------------------------------------------------------
# 결과 저장
# ---------------------------------------------------------------------------
def test_results():
    """결과 저장: 번호 형식·개수·크기·이름·깨진 파일"""
    with tempfile.TemporaryDirectory() as folder:
        store = results.ResultStore(folder)

        def code(work):
            try:
                work()
            except results.ResultError as e:
                return e.code
            return None

        rid = store.save("swing", "  첫 결과  ", {"a": 1}, {"headline": "한 줄"})
        check("번호 형식과 저장·읽기", results.RID_RE.fullmatch(rid) and store.get(rid)["name"] == "첫 결과")
        check("목록에 머리 문장", store.list_results()["items"][0]["headline"] == "한 줄")
        store.rename(rid, "새 이름")
        check("이름 바꾸기", store.get(rid)["name"] == "새 이름" and store.list_results()["items"][0]["name"] == "새 이름")
        for bad in ("../x", "r_123", "r_" + "g" * 12, rid + "\n", None):
            check(f"잘못된 번호 거부 {bad!r}", code(lambda: store.get(bad)) == "NOT_FOUND"
                  and code(lambda: store.delete(bad)) == "NOT_FOUND")
        for bad in ("", "  ", "a" * 31, "줄\n바꿈", "뒤\u202e집기", 5):
            check(f"잘못된 이름 거부 {bad!r}", code(lambda: store.save("dca", bad, {}, {})) == "INVALID")
        check("모르는 종류·NaN·2MB 초과 거부", code(lambda: store.save("x", "n", {}, {})) == "INVALID"
              and code(lambda: store.save("dca", "n", {}, {"v": float("nan")})) == "INVALID"
              and code(lambda: store.save("dca", "n", {}, {"v": "a" * (2 * 1024 * 1024)})) == "INVALID")

        broken = "r_" + "0" * 12
        with open(os.path.join(folder, broken + ".json"), "w", encoding="utf-8") as f:
            f.write("{깨짐")
        listed = store.list_results()
        check("깨진 파일은 목록에서 빼고 알림", [r["id"] for r in listed["items"]] == [rid] and listed["broken"] == [broken]
              and listed["notes"], str(listed))
        for n in range(48):
            store.save("dca", f"n{n}", {}, {})
        check("50개 상한(깨진 파일 포함)", code(lambda: store.save("dca", "n", {}, {})) == "LIMIT_REACHED")
        store.delete(rid)
        check("지우면 다시 저장 가능", code(lambda: store.save("dca", "n", {}, {})) is None
              and code(lambda: store.get(rid)) == "NOT_FOUND")
        check("임시 파일이 남지 않음", not [n for n in os.listdir(folder) if n.endswith(".tmp")])
    check("13. 내장 이름 list 를 가리지 않음", not hasattr(results, "list"))


# ---------------------------------------------------------------------------
# 계산 시간
# ---------------------------------------------------------------------------
def test_speed():
    """가장 큰 입력의 계산 시간(이 PC). 출력이 JSON 으로 바뀌는지도 봅니다"""
    def timed(label, work):
        start = time.perf_counter()
        out = work()
        spent = time.perf_counter() - start
        size = len(json.dumps(out, allow_nan=False, ensure_ascii=False).encode("utf-8"))
        print(f"    {label}: {spent:.2f}초, 결과 {size / 1024:.0f}KB")
        check(f"{label}: 1.5초 안, 2MB 안", spent < 1.5 and size < 2 * 1024 * 1024, f"{spent:.2f}초 {size}")
        return out

    days = trading_dates(7560, "1996-01-01")
    noisy = [100 * (1 + 0.3 * math.sin(n / 9.0) + 0.1 * math.sin(n / 2.0)) for n in range(7560)]
    bars = series(noisy, days[0])
    end = days[-1]
    start = f"{int(end[:4]) - 29}{end[4:]}"
    out = timed("정기 매수 매일 30년 1종목", lambda: run_dca(
        dca_plan(start=start, end=end, schedule="daily", weekday=None), {"AAA": bars}, {}, {}))
    check("자산 곡선 1,000점·거래 2,000건으로 줄임", len(out["curve"]) == 1000 and len(out["buys"]) == 2000
          and out["buys_truncated"])
    items = tuple(("US", s, 20) for s in ("AAA", "BBB", "CCC", "DDD", "EEE"))
    fx = {d: 1300.0 for d in days}
    timed("정기 매수 매주 30년 5종목(원화)", lambda: run_dca(
        dca_plan(items=items, start=start, end=end, currency="KRW", amount=1_000_000),
        {s: bars for _, s, _ in items}, fx, {}))

    twenty = f"{int(end[:4]) - 20}{end[4:]}"
    five_thousand = swing_plan(bars, start=twenty, end=end, sell_up_pct=0.5, buy_down_pct=0.5, stop_loss_pct=5.0,
                               after_stop="rebuy")
    timed("사팔사팔 일봉 20년", lambda: run_swing(five_thousand, bars))
    ups = [0.5, 1, 2, 3, 5, 7, 10]
    out = timed("간격표 49칸 × 일봉 20년", lambda: run_grid(five_thousand, bars, (), ups, ups))
    check("간격표 봉 × 칸이 상한에 가까움", out["total_cells"] == 49)
    five = walk(5, [market_day(d) for d in trading_dates(60)])
    timed("간격표 49칸 × 5분봉 60일", lambda: run_grid(
        swing_plan(five, bar="5m", start=trading_dates(1)[0], end=trading_dates(60)[-1]), five, (), ups, ups))


TESTS = [test_dca_examples, test_dca_returns, test_dca_calendar_and_money, test_dca_market_fees, test_dca_inputs_and_limits,
         test_swing_examples, test_swing_rules, test_swing_dividend_reinvest, test_swing_inputs, test_manual, test_grid,
         test_fix_calc, test_fix_notes, test_engine_match, test_results, test_speed]

if __name__ == "__main__":
    sys.exit(finish(TESTS))
