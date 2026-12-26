"""옛 실거래 봇의 설정을 새 실제 계좌의 설정으로 옮깁니다 (설계 9.4장). 옛 파일은 읽기만 합니다.

- 옮긴 계좌는 꺼진 상태이고 기법도 꺼져 있습니다. 총액과 1회 최대 금액은 비워 둡니다(사용자가 직접 넣은 뒤에만 켤 수 있음).
- 값을 그대로 옮길 수 없으면 더 조심스러운 값이나 기본값을 쓰고 notes 로 알립니다.
- 옛 봇이 가지고 있던 주식은 사용자의 보유로 봅니다. 새 봇은 팔지 않습니다.
"""
from __future__ import annotations

import json
import time

from core.trading import market_time as mt
from core.trading.config_schema import LIMIT_SPECS, SYMBOL_RE, default_config
from core.trading.filters import FILTERS
from core.trading.guards import GUARDS
from core.trading.methods.registry import METHODS
from core.trading.models import BAR_SECONDS, money

_KEYS = ("ticker", "market", "interval", "n_percent", "m_percent", "x_percent", "k_percent", "initial_balance",
         "max_daily_loss_limit", "start_time", "use_adx_filter", "adx_period", "adx_threshold", "use_rsi_filter", "rsi_period",
         "rsi_threshold", "use_vwap_band", "vwap_band_sigma")
NEW_GUARDS = ("새로 생긴 보호가 켜져 있습니다: 수수료를 포함한 본전보다 싸게 익절하지 않기, 손절한 종목은 그날 다시 사지 않기, "
              "가격이 조금 바뀌었을 때는 주문을 다시 내지 않기, 거래가 너무 적은 종목은 사지 않기, 장이 끝날 무렵에는 새로 사지 않기.")


def read_legacy() -> dict | None:
    """옛 설정 파일에서 실거래 매매 값만 꺼냅니다(키나 비밀번호는 읽어 오지 않음). 없거나 읽을 수 없으면 None."""
    from core.vwap import config_manager
    try:
        with open(config_manager.CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    out = {f"real_{key}": data[f"real_{key}"] for key in _KEYS if f"real_{key}" in data}
    return out if "real_ticker" in out else None


class _Mover:
    def __init__(self, notes: list[str]):
        self.notes = notes

    def put(self, target: dict, specs, key: str, value: object, name: str) -> None:
        """허용 범위 안이면 그대로, 밖이면 가까운 끝값으로 옮기고 알립니다. 숫자가 아니면 기본값을 둡니다."""
        spec = next(s for s in specs if s.key == key)
        try:
            number = float(value)
            if number != number:
                raise ValueError
        except (TypeError, ValueError):
            self.notes.append(f"{name}: 예전 값을 읽을 수 없어 기본값 {target[key]}{spec.unit}로 두었습니다.")
            return
        fixed = min(max(number, spec.min), spec.max)
        if fixed != number:
            self.notes.append(f"{name}: 예전 값 {number:g}{spec.unit}은 새 허용 범위를 벗어나 {fixed:g}{spec.unit}로 바꿨습니다.")
        target[key] = int(fixed) if spec.kind == "int" else fixed


def _first_minutes(market: str, start: object, today: str) -> int | None:
    """옛 거래 시작 시각(한국 시각 HH:MM)이 장 시작 몇 분 뒤인지. 장 시작 전이면 None."""
    if not isinstance(start, str) or ":" not in start:
        return None
    day = mt.rule_day(market, today)
    while day is None:
        today = mt.shift(today, 1)
        day = mt.rule_day(market, today)
    try:
        hour, minute = (int(part) for part in start.split(":"))
    except ValueError:
        return None
    opened = (day.open_ts + 9 * 3600) % 86_400 // 60
    after = (hour * 60 + minute - opened) % 1440
    return after if after < 720 else None


def build_real_config(old: dict, today: str | None = None) -> tuple[dict | None, list[str]]:
    """(새 설정, 화면에 보여 줄 알림). 옮길 수 없는 설정이면 (None, 까닭)."""
    def was(key: str, default=None):
        return old.get(f"real_{key}", default)

    notes: list[str] = []
    ticker = str(was("ticker") or "").strip().upper()
    market = str(was("market") or "").strip().upper()
    if market not in ("US", "KR"):
        market = "KR" if ticker[:1].isdigit() else "US"
    use_band = was("use_vwap_band") is True
    try:
        n_pct = float(was("n_percent"))
    except (TypeError, ValueError):
        n_pct = 0.0
    if not use_band and not n_pct >= 0.05:
        return None, ["예전 설정의 매수 이격률(N%)이 0.05%보다 작아 옮기지 않았습니다. 평균 가격 바로 아래에서 계속 사고팔게 되어 "
                      "수수료 손해가 커집니다. 새로 설정해 주세요."]

    raw = default_config("real", market)
    raw["name"] = "실거래"
    move = _Mover(notes)
    if SYMBOL_RE[market].fullmatch(ticker):
        raw["symbols"] = [{"symbol": ticker, "name": ""}]
    else:
        notes.append("예전 종목 코드를 읽을 수 없어 종목을 비워 두었습니다. 종목을 골라 주세요.")
    if was("interval") in BAR_SECONDS:
        raw["bar"] = was("interval")

    method, specs = raw["methods"]["vwap_reversion"]["params"], METHODS["vwap_reversion"].spec.params
    method["use_band"] = use_band
    if not use_band or n_pct >= 0.05:
        move.put(method, specs, "n_pct", n_pct, "매수 이격률(N%)")
    move.put(method, specs, "m_pct", was("m_percent"), "매도 이격률(M%)")
    move.put(method, specs, "sigma", was("vwap_band_sigma", method["sigma"]), "흔들리는 폭의 배수")

    stop, stop_specs = raw["guards"]["stop_loss"]["params"], GUARDS["stop_loss"].params
    for key in ("pct", "overnight_pct"):
        move.put(stop, stop_specs, key, was("x_percent"), "손절 비율(X%)")
    raw["guards"]["flatten"]["on"] = False
    limits = raw["limits"]
    move.put(limits, LIMIT_SPECS, "position_pct", was("k_percent"), "투자 비중(K%)")
    move.put(limits, LIMIT_SPECS, "daily_loss_pct", was("max_daily_loss_limit"), "하루 손실 한도")
    limits["max_positions"] = 1

    for name, title in (("adx", "ADX"), ("rsi", "RSI")):
        item, filter_specs = raw["filters"][name], FILTERS[name].spec.params
        item["on"] = was(f"use_{name}_filter") is True
        if item["on"]:
            move.put(item["params"], filter_specs, "period", was(f"{name}_period"), f"{title} 기간")
            move.put(item["params"], filter_specs, "reversal_max", was(f"{name}_threshold"), f"{title} 기준값")
    first = _first_minutes(market, was("start_time"), today or mt.local_date(market, time.time()))
    edges = raw["filters"]["session_edges"]["params"]
    if first is not None and first > edges["first_min"]:
        move.put(edges, FILTERS["session_edges"].spec.params, "first_min", first, "장 시작 뒤 쉬는 시간")
        notes.append(f"거래 시작 시각({was('start_time')})은 '장 시작 뒤 {edges['first_min']}분 동안 쉬기'로 옮겼습니다. "
                     "미국 서머타임이 바뀌어도 장 시작에 맞춰 움직입니다.")

    notes.append(NEW_GUARDS)
    notes.append("장 마감 전 정리는 예전처럼 꺼 두었습니다. 산 종목을 하루 넘겨 가지고 있을 수 있습니다.")
    notes.append("기법은 모두 꺼 두었습니다. 'VWAP 되돌림'에 예전 값을 넣어 두었으니 확인한 뒤 켜 주세요.")
    base = was("initial_balance")
    known = f"예전 기준 자본금은 {money(market, float(base))}이었습니다. " if isinstance(base, (int, float)) and base > 0 else ""
    notes.append(f"봇에게 맡길 총액과 1회 최대 금액은 비워 두었습니다. {known}직접 정해야 켤 수 있습니다.")
    notes.append("예전 봇이 산 주식은 직접 산 주식으로 봅니다. 새 봇은 그 주식을 팔지 않고, 손절도 하지 않습니다.")
    return raw, notes
