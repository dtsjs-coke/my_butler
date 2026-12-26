"""지키기: 기법과 상관없이 파는 이유 (설계 5.4장).

손절가는 손절·기법의 손절선·따라가는 손절 중 가장 높은 값(가장 먼저 닿는 값)입니다.
"""
from __future__ import annotations

from dataclasses import dataclass

from core.trading.methods.base import ParamSpec
from core.trading.methods.registry import holds_overnight
from core.trading.models import BAR_SECONDS, AccountConfig, MarketDay, Position, day_number, round_price


@dataclass(frozen=True)
class GuardSpec:
    id: str
    name: str
    summary: str
    params: tuple[ParamSpec, ...] = ()
    default_on: bool = False


_ALL = (
    GuardSpec("stop_loss", "손절", "산 가격보다 정한 비율만큼 내리면 팝니다. 실거래에서는 끌 수 없습니다.",
              (ParamSpec("pct", "손절 폭", "float", 3.0, 0.1, 20, 0.1, "하루 안에 파는 기법으로 산 종목에 씁니다.", "%"),
               ParamSpec("overnight_pct", "밤을 넘기는 기법의 손절 폭", "float", 8.0, 0.1, 40, 0.1,
                         "며칠씩 들고 가는 기법으로 산 종목에 씁니다.", "%")), default_on=True),
    GuardSpec("take_profit", "익절", "산 가격보다 정한 비율만큼 오르면 팝니다.",
              (ParamSpec("pct", "익절 폭", "float", 5.0, 0.1, 100, 0.1, "", "%"),)),
    GuardSpec("trailing", "따라가는 손절", "어느 정도 오른 뒤에는 가장 높았던 가격을 따라 손절가를 올립니다.",
              (ParamSpec("start_pct", "따라가기 시작할 상승 폭", "float", 2.0, 0.1, 50, 0.1,
                         "산 가격보다 이만큼 오르면 따라가기 시작합니다.", "%"),
               ParamSpec("trail_pct", "가장 높았던 가격에서 내린 폭", "float", 1.5, 0.1, 30, 0.1,
                         "가장 높았던 가격보다 이만큼 내리면 팝니다.", "%"))),
    GuardSpec("max_hold", "오래 들고 있지 않기", "정한 거래일이 지나면 팝니다.",
              (ParamSpec("days", "들고 있을 거래일", "int", 10, 1, 250, 1, "산 날도 하루로 셉니다.", "일"),)),
    GuardSpec("flatten", "장 마감 전 정리", "장이 끝나기 전에 팔아 밤사이 위험을 피합니다.",
              (ParamSpec("min", "장이 끝나기 몇 분 전", "int", 10, 1, 60, 1,
                         "판단 봉이 이보다 길면 마지막 판단 때 정리합니다.", "분"),
               ParamSpec("scope", "정리할 종목", "choice", "intraday",
                         choices=(("intraday", "하루 안에 파는 기법으로 산 것만"), ("all", "모두")))), default_on=True),
    GuardSpec("no_rebuy_after_stop", "손절한 날 다시 사지 않기",
              "손절선에 닿아 판 종목은 그날 다시 사지 않습니다. 따라가는 손절로 이익을 남기고 판 경우도 같습니다.", default_on=True),
)
GUARDS: dict[str, GuardSpec] = {spec.id: spec for spec in _ALL}


def entry_stop_pct(cfg: AccountConfig, method_id: str) -> float | None:
    """그 기법으로 산 종목에 쓰는 손절 폭(%). 손절이 꺼져 있으면 None."""
    p = cfg.guard("stop_loss")
    if p is None:
        return None
    return p["overnight_pct"] if holds_overnight(method_id) else p["pct"]


def stop_line(cfg: AccountConfig, pos: Position) -> tuple[float, str] | None:
    """(손절가, 사유 코드). 손절이 하나도 없으면 None. 시세 없이 보유 기록만으로 정해집니다."""
    lines = []
    pct = entry_stop_pct(cfg, pos.method_id)
    if pct is not None:
        lines.append((pos.entry_price * (1.0 - pct / 100.0), "STOP_LOSS"))
    if pos.method_stop is not None:
        lines.append((pos.method_stop, "METHOD_STOP"))
    trailing = cfg.guard("trailing")
    if trailing is not None and pos.high_since_entry >= pos.entry_price * (1.0 + trailing["start_pct"] / 100.0):
        lines.append((pos.high_since_entry * (1.0 - trailing["trail_pct"] / 100.0), "TRAILING_STOP"))
    if not lines:
        return None
    price, code = max(lines, key=lambda line: line[0])
    return round_price(cfg.market, price, "SELL"), code


def take_profit_price(cfg: AccountConfig, pos: Position) -> float | None:
    p = cfg.guard("take_profit")
    return None if p is None else pos.entry_price * (1.0 + p["pct"] / 100.0)


def flatten_window_sec(cfg: AccountConfig, method_id: str) -> int | None:
    """그 기법으로 산 종목을 장이 끝나기 몇 초 전부터 정리하는지. 정리 대상이 아니면 None.

    판단 봉이 정한 시간보다 길면 봉 길이를 씁니다. 그래야 그날의 마지막 판단에서 반드시 정리됩니다.
    """
    p = cfg.guard("flatten")
    if p is None or (p["scope"] == "intraday" and holds_overnight(method_id)):
        return None
    return max(p["min"] * 60, BAR_SECONDS[cfg.bar])


def time_exit(cfg: AccountConfig, pos: Position, day: MarketDay, now: int) -> str | None:
    """시간 때문에 팔아야 하면 사유 코드("FLATTEN" | "MAX_HOLD")."""
    window = flatten_window_sec(cfg, pos.method_id)
    if window is not None:
        # 전날 정리하지 못하고 남은 종목(서버가 꺼져 있었던 때 등)은 기다리지 않고 바로 정리합니다
        left_over = day_number(pos.entry_day) < day_number(day.date)
        if left_over or day.trade_end_ts - now <= window:
            return "FLATTEN"
    hold = cfg.guard("max_hold")
    if hold is not None and pos.days_held >= hold["days"]:
        return "MAX_HOLD"
    return None
