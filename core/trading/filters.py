"""거르개: 사지 않을 이유 (설계 5.3장). 파는 것은 막지 않습니다.

[거르개를 추가하는 방법] 본보기: Liquidity
- spec = FilterSpec(...) 과 check(...) 를 가진 클래스를 만들고 맨 아래 목록에 넣습니다. 화면에 보이는 순서입니다.
- check 는 Check 묶음을 돌려줍니다. 하나라도 ok=False 면 엔진이 그 기법의 새 매수를 막고 note 를 보여 줍니다.
- x 는 그 기법의 시간 단위(판단 봉 또는 일봉), daily 는 전 거래일까지의 일봉, spec 은 기법의 MethodSpec 입니다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, Protocol

from core.trading.indicators import WILDER_WARMUP, SymbolCtx
from core.trading.methods.base import MethodSpec, ParamSpec, data_short
from core.trading.models import Check, MarketDay, money, money_unit


def _wilder_bars(params: Mapping) -> int:
    return WILDER_WARMUP * params["period"]


@dataclass(frozen=True)
class FilterSpec:
    id: str
    name: str
    summary: str
    params: tuple[ParamSpec, ...]
    default_on: bool = False
    needs_bars: Callable[[Mapping], int] = lambda params: 0      # 기법의 시간 단위(x)로 필요한 봉 수


class Filter(Protocol):
    spec: FilterSpec

    def check(self, x: SymbolCtx, daily: SymbolCtx | None, index_daily: SymbolCtx | None, spec: MethodSpec,
              p: Mapping, day: MarketDay, now: int) -> tuple[Check, ...]: ...


class AdxStrength:
    spec = FilterSpec(
        "adx", "추세 세기", "되돌림을 노릴 때는 한쪽으로 세게 가는 종목을 피합니다. 흐름을 따라갈 때는 힘이 약한 종목을 피합니다.",
        (ParamSpec("period", "ADX 기간", "int", 14, 2, 100, 1, "추세의 힘을 재는 ADX의 기간입니다.", "개"),
         ParamSpec("reversal_max", "되돌림 기법의 ADX 상한", "float", 25, 5, 100, 1, "ADX가 이 값 이상이면 사지 않습니다."),
         ParamSpec("trend_min", "흐름 따라가기 기법의 ADX 하한", "float", 20, 0, 60, 1, "ADX가 이 값보다 낮으면 사지 않습니다.")),
        needs_bars=_wilder_bars)

    def check(self, x, daily, index_daily, spec, p, day, now):
        value = x.adx(p["period"])
        if value is None:
            return (data_short("자료가 모자라 ADX를 계산할 수 없습니다."),)
        if spec.family == "reversal":
            limit = p["reversal_max"]
            return (Check("adx_max", "추세 세기(ADX)", value, limit, "<", value < limit, "",
                          f"추세가 너무 셉니다(ADX {value:.1f}, 기준 {limit:g} 미만)."),)
        limit = p["trend_min"]
        return (Check("adx_min", "추세 세기(ADX)", value, limit, ">=", value >= limit, "",
                      f"추세의 힘이 약합니다(ADX {value:.1f}, 기준 {limit:g} 이상)."),)


class RsiHeat:
    spec = FilterSpec(
        "rsi", "과열·과매도", "이미 많이 오른 종목은 사지 않습니다. 되돌림을 노릴 때는 충분히 내려온 종목만 삽니다. "
        "스스로 RSI를 보는 '짧은 과매도' 기법에는 쓰지 않습니다.",
        (ParamSpec("period", "RSI 기간", "int", 14, 2, 100, 1, "오르내림의 쏠림을 재는 RSI의 기간입니다.", "개"),
         ParamSpec("reversal_max", "되돌림 기법의 RSI 상한", "float", 35, 1, 100, 1, "RSI가 이 값보다 높으면 사지 않습니다."),
         ParamSpec("trend_max", "흐름 따라가기 기법의 RSI 상한", "float", 75, 50, 100, 1, "RSI가 이 값보다 높으면 사지 않습니다.")),
        needs_bars=_wilder_bars)

    def check(self, x, daily, index_daily, spec, p, day, now):
        value = x.rsi(p["period"])
        if value is None:
            return (data_short("자료가 모자라 RSI를 계산할 수 없습니다."),)
        reversal = spec.family == "reversal"
        limit = p["reversal_max"] if reversal else p["trend_max"]
        why = "아직 충분히 내려오지 않았습니다" if reversal else "이미 너무 많이 올랐습니다"
        return (Check("rsi_max", "과열·과매도(RSI)", value, limit, "<=", value <= limit, "",
                      f"{why}(RSI {value:.1f}, 기준 {limit:g} 이하)."),)


class MarketTrend:
    """어느 ETF 의 일봉을 index_daily 로 줄지는 실행기가 index 값을 보고 정합니다."""
    spec = FilterSpec(
        "market_trend", "시장 방향", "시장 전체가 내려가는 때에는 사지 않습니다. 시장을 대표하는 상품의 가격으로 봅니다.",
        (ParamSpec("index", "시장을 대표하는 상품", "choice", {"US": "SPY", "KR": "069500"},
                   choices={"US": (("SPY", "SPY(S&P 500)"), ("QQQ", "QQQ(나스닥 100)")),
                            "KR": (("069500", "KODEX 200(069500)"),)}, help="이 상품의 일봉으로 시장 방향을 봅니다."),
         ParamSpec("n", "평균을 낼 날 수", "int", 50, 10, 200, 5, "어제 끝난 가격이 이 기간의 평균보다 높아야 삽니다.", "일")))

    def check(self, x, daily, index_daily, spec, p, day, now):
        average = index_daily.sma(p["n"]) if index_daily is not None else None
        if average is None:
            return (data_short(f"시장 일봉이 {p['n']}일보다 적어 시장 방향을 확인할 수 없습니다."),)
        close = index_daily.c()
        return (Check("index_above_average", f"시장({p['index']})이 {p['n']}일 평균 위", close, average, ">", close > average,
                      money_unit(day.market),
                      f"시장이 내려가는 때입니다({p['index']} {money(day.market, close)}, "
                      f"{p['n']}일 평균 {money(day.market, average)})."),)


class Liquidity:
    DAYS = 20
    spec = FilterSpec(
        "liquidity", "거래대금", "하루에 거래되는 돈이 너무 적은 종목은 사지 않습니다. 원하는 가격에 사고팔기 어렵기 때문입니다.",
        (ParamSpec("min_value", "최근 20일 평균 거래대금", "float", {"US": 5_000_000, "KR": 1_000_000_000},
                   0, 1_000_000_000_000_000, 1_000_000, "평균이 이보다 적으면 사지 않습니다."),),
        default_on=True)

    def check(self, x, daily, index_daily, spec, p, day, now):
        average = daily.avg_value(self.DAYS, back=0) if daily is not None else None
        if average is None:
            return (data_short(f"일봉이 {self.DAYS}일보다 적어 거래대금을 확인할 수 없습니다."),)
        limit = p["min_value"]
        return (Check("min_value", "20일 평균 거래대금", average, limit, ">=", average >= limit, money_unit(day.market),
                      f"거래되는 돈이 너무 적습니다(20일 평균 {money(day.market, average)}, "
                      f"기준 {money(day.market, limit)} 이상)."),)


class SessionEdges:
    spec = FilterSpec(
        "session_edges", "장 시작·끝", "장이 막 열린 때와 끝나기 직전에는 가격이 크게 흔들려 사지 않습니다.",
        (ParamSpec("first_min", "장 시작 뒤 쉬는 시간", "int", 5, 0, 180, 1,
                   "장이 열린 뒤 이 시간이 지나야 삽니다. 일봉으로 정하는 기법에는 쓰지 않습니다.", "분"),
         ParamSpec("last_min", "장 끝나기 전 쉬는 시간", "int", 15, 0, 180, 1,
                   "장이 끝나기 전 이 시간부터는 새로 사지 않습니다.", "분")),
        default_on=True)

    def check(self, x, daily, index_daily, spec, p, day, now):
        checks = []
        if spec.timeframe == "intraday":
            passed = (now - day.open_ts) / 60
            checks.append(Check("after_open", "장이 열린 뒤 지난 시간", passed, p["first_min"], ">=",
                                passed >= p["first_min"], "분",
                                f"장이 열린 지 {passed:.0f}분밖에 안 됐습니다({p['first_min']}분이 지나야 삽니다)."))
        left = (day.trade_end_ts - now) / 60
        checks.append(Check("before_close", "장이 끝나기까지 남은 시간", left, p["last_min"], ">", left > p["last_min"], "분",
                            f"장이 끝나기까지 {left:.0f}분 남았습니다({p['last_min']}분 전까지만 삽니다)."))
        return tuple(checks)


_ALL: tuple[Filter, ...] = (
    AdxStrength(),
    RsiHeat(),
    MarketTrend(),
    Liquidity(),
    SessionEdges(),
)

FILTERS: dict[str, Filter] = {item.spec.id: item for item in _ALL}
if len(FILTERS) != len(_ALL):
    raise RuntimeError("거르개 id 가 겹칩니다")
