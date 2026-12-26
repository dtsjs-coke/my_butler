"""계좌 설정의 기본값과 검사 (설계 3장). 저장·시작·매 주기에서 같은 validate_config 를 씁니다(ADR-0018).

- 모르는 칸, 빠진 칸, 범위 밖의 값은 모두 거부하고 어느 칸이 왜 틀렸는지 알려 줍니다. 값을 몰래 고치지 않습니다.
  (예외: 이름 앞뒤의 공백은 지웁니다.)
- 기본이 '꺼짐'인 기법·거르개·지키기는 설정에 없으면 꺼진 것으로 봅니다. 나중에 기법이 늘어도 옛 계좌를 그대로 쓰기 위함입니다.
  기본이 '켜짐'인 거르개·지키기는 꼭 있어야 합니다. 보호가 말없이 빠지지 않게 하기 위함입니다.
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from functools import partial
from typing import Mapping

from core.trading.filters import FILTERS
from core.trading.guards import GUARDS
from core.trading.methods.base import ParamSpec, default_params
from core.trading.methods.registry import METHODS
from core.trading.models import (BAR_SECONDS, MARKETS, AccountConfig, Cost, EmergencyStop, Limits, RealLimits, Switch,
                                 SymbolItem, money)

SCHEMA = 1
MAX_SYMBOLS = 20
NOTIFY = {"none": "받지 않음", "summary": "하루 요약", "trades": "체결마다"}
MAX_ORDER_AMOUNT = {"US": 30_000, "KR": 50_000_000}      # 실거래 1회 주문 금액의 코드 상한
_MAX_BUDGET = 1_000_000_000_000

_ID = {"paper": re.compile(r"p_[0-9a-f]{8}"), "real": re.compile(r"real")}
SYMBOL_RE = {"US": re.compile(r"[A-Z]{1,5}([.\-][A-Z]{1,2})?"), "KR": re.compile(r"[0-9][0-9A-Z]{5}")}
_SYMBOL_HELP = {"US": "AAA, BRK.B 같은 영어 대문자", "KR": "숫자로 시작하는 6자리"}

LIMIT_SPECS = (
    ParamSpec("max_positions", "한 번에 들고 있을 종목 수", "int", 3, 1, 20, 1, unit="개"),
    ParamSpec("position_pct", "한 종목에 쓸 비중", "float", 20, 1, 100, 1, unit="%"),
    ParamSpec("cash_reserve_pct", "남겨 둘 현금", "float", 5, 0, 90, 1, unit="%"),
    ParamSpec("daily_loss_pct", "하루 손실 한도", "float", 5, 0.5, 20, 0.5, unit="%"),
    ParamSpec("orders_per_hour", "1시간 주문 상한", "int", 20, 1, 60, 1, unit="번"),
    ParamSpec("orders_per_day", "하루 주문 상한", "int", 60, 1, 200, 1, unit="번"),
    ParamSpec("reprice_pct", "주문 가격을 바꿀 차이", "float", 0.3, 0.05, 5, 0.05, unit="%"),
    ParamSpec("reprice_min_sec", "주문 가격을 바꾸는 간격", "int", 300, 60, 3600, 60, unit="초"),
)
COST_SPECS = (
    ParamSpec("fee_buy_pct", "살 때 수수료", "float", {"US": 0.1, "KR": 0.015}, 0, 2, 0.001, unit="%"),
    ParamSpec("fee_sell_pct", "팔 때 수수료", "float", {"US": 0.1, "KR": 0.015}, 0, 2, 0.001, unit="%"),
    ParamSpec("tax_sell_pct", "팔 때 세금", "float", {"US": 0.0, "KR": 0.20}, 0, 2, 0.001, unit="%"),
    ParamSpec("slippage_side_pct", "체결 오차", "float", 0.025, 0, 2, 0.005, unit="%"),
    ParamSpec("limit_fill_buffer_pct", "지정가를 이만큼 지나야 체결로 인정", "float", 0.02, 0, 2, 0.005, unit="%"),
)
_EMERGENCY = (
    ParamSpec("on", "비상 손절", "bool", False),
    ParamSpec("gap_pct", "비상 손절 간격", "float", 1.0, 0.5, 5, 0.1, unit="%"),
)


@dataclass(frozen=True)
class FieldError:
    path: str           # 예: "methods.vwap_reversion.params.n_pct"
    message: str        # 사용자에게 그대로 보여 줄 문장


# ---------------------------------------------------------------- 기본값
def default_config(kind: str, market: str) -> dict:
    """새 계좌의 처음 값. id·이름·종목(실거래는 금액도)은 비어 있어 채운 뒤에야 검사를 통과합니다."""
    if kind not in _ID or market not in MARKETS:
        raise ValueError(f"모르는 계좌 종류 또는 시장: {kind!r}, {market!r}")
    raw = {
        "schema": SCHEMA, "id": "real" if kind == "real" else "", "kind": kind, "name": "", "market": market,
        "created_at": 0, "archived": False, "rev": 1, "bar": "5m", "symbols": [],
        "methods": {m.spec.id: {"on": False, "priority": n, "params": default_params(m.spec.params, market)}
                    for n, m in enumerate(METHODS.values(), start=1)},
        "filters": {f.spec.id: {"on": f.spec.default_on, "params": default_params(f.spec.params, market)}
                    for f in FILTERS.values()},
        "guards": {g.id: {"on": g.default_on, "params": default_params(g.params, market)} for g in GUARDS.values()},
        "limits": default_params(LIMIT_SPECS, market),
        "cost": default_params(COST_SPECS, market),
        "notify": "trades" if kind == "real" else "summary",
    }
    if kind == "real":
        raw["real_limits"] = {"budget_total": 0, "max_order_amount": 0, "allow_shared_symbols": False,
                              "emergency_stop": default_params(_EMERGENCY, market)}
    return raw


# ---------------------------------------------------------------- 검사
def _shown(value: object) -> str:
    """화면 문장에 넣을 입력값. 길면 자릅니다."""
    if value is None or value == "":
        return "비어 있음"
    if isinstance(value, bool):
        return "켜짐" if value else "꺼짐"
    text = str(value)
    return text if len(text) <= 30 else text[:30] + "…"


def _is_number(value: object, integer: bool) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (not integer and isinstance(value, float) and math.isfinite(value))


class _Checker:
    """틀린 칸을 모으면서 읽습니다. 틀린 칸은 None 으로 읽히고, 하나라도 있으면 설정을 만들지 않습니다."""

    def __init__(self, market: str):
        self.market = market
        self.errors: list[FieldError] = []

    def fail(self, path: str, message: str) -> None:
        self.errors.append(FieldError(path, message))

    def section(self, raw: object, path: str, name: str, keys: set[str], optional: frozenset = frozenset(),
                labels: Mapping[str, str] | None = None) -> dict:
        """묶음 하나. 모르는 칸과 빠진 칸을 알립니다. labels: 칸 이름 → 화면에 보이는 이름."""
        head = f"{name}: " if name else ""
        if not isinstance(raw, dict):
            self.fail(path, f"{head}설정 묶음의 모양이 올바르지 않습니다.")
            return {}
        prefix = path + "." if path else ""
        for key in raw:
            if key not in keys:
                self.fail(prefix + _shown(key), f"{head}지금은 쓰지 않는 항목이 들어 있습니다. ({_shown(key)})")
        for key in sorted(keys - optional - set(raw)):
            self.fail(prefix + key, f"{head}빠진 항목이 있습니다. ({(labels or {}).get(key, key)})")
        return raw

    def param(self, spec: ParamSpec, value: object, path: str, name: str) -> object:
        label = f"{name} - {spec.label}" if name else spec.label
        if spec.kind == "bool":
            if isinstance(value, bool):
                return value
            self.fail(path, f"{label}: 켜기 또는 끄기만 고를 수 있습니다. (입력값: {_shown(value)})")
        elif spec.kind == "choice":
            choices = dict(spec.choices_for(self.market))
            if isinstance(value, str) and value in choices:
                return value
            self.fail(path, f"{label}: {', '.join(choices.values())} 중에서 골라 주세요. (입력값: {_shown(value)})")
        else:
            integer = spec.kind == "int"
            allowed = f"{spec.min:,}~{spec.max:,}{spec.unit}"
            if not _is_number(value, integer):
                self.fail(path, f"{label}: {'소수점 없는 숫자' if integer else '숫자'}로 {allowed} 사이여야 합니다. "
                                f"(입력값: {_shown(value)})")
            elif not spec.min <= value <= spec.max:
                self.fail(path, f"{label}: {allowed} 사이여야 합니다. (입력값: {_shown(value)})")
            else:
                return value
        return None

    def params(self, specs: tuple[ParamSpec, ...], raw: object, path: str, name: str) -> dict:
        raw = self.section(raw, path, name, {spec.key for spec in specs}, labels={spec.key: spec.label for spec in specs})
        return {spec.key: self.param(spec, raw[spec.key], f"{path}.{spec.key}", name) for spec in specs
                if spec.key in raw}

    def flag(self, value: object, path: str, name: str) -> bool | None:
        if isinstance(value, bool):
            return value
        self.fail(path, f"{name}: 켜기 또는 끄기만 고를 수 있습니다. (입력값: {_shown(value)})")
        return None

    def whole(self, value: object, minimum: int, path: str, name: str) -> int | None:
        if _is_number(value, True) and value >= minimum:
            return value
        self.fail(path, f"{name}: {minimum} 이상의 소수점 없는 숫자여야 합니다. (입력값: {_shown(value)})")
        return None

    def switches(self, raw: object, path: str, name: str, specs: Mapping, with_priority: bool = False) -> dict:
        """기법·거르개·지키기 묶음."""
        optional = frozenset(k for k, spec in specs.items() if not getattr(spec, "default_on", False))
        raw = self.section(raw, path, name, set(specs), optional)
        out = {}
        for key, spec in specs.items():
            if key not in raw:
                continue
            here = f"{path}.{key}"
            item = self.section(raw[key], here, spec.name, {"on", "params"} | ({"priority"} if with_priority else set()))
            on = self.flag(item["on"], f"{here}.on", spec.name) if "on" in item else None
            params = self.params(spec.params, item["params"], f"{here}.params", spec.name) if "params" in item else {}
            priority = None
            if "priority" in item:
                priority = self.param(ParamSpec("priority", "우선순위", "int", 1, 1, 99), item["priority"],
                                      f"{here}.priority", spec.name)
            out[key] = Switch(on, params, priority)
        return out


def _check_name(check: _Checker, value: object) -> str | None:
    name = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(name) <= 30:
        check.fail("name", "계좌 이름: 1~30자로 적어 주세요.")
    elif _has_control(name):
        check.fail("name", "계좌 이름: 줄바꿈이나 보이지 않는 글자는 쓸 수 없습니다.")
    else:
        return name
    return None


def _has_control(text: str) -> bool:
    """줄바꿈·제어문자, 글자 방향을 뒤집는 문자가 있는지."""
    return any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") or "\u202a" <= ch <= "\u202e"
               or "\u2066" <= ch <= "\u2069" for ch in text)


def _check_symbols(check: _Checker, raw: object) -> tuple[SymbolItem, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SYMBOLS:
        check.fail("symbols", f"종목 목록: 1~{MAX_SYMBOLS}개를 골라 주세요.")
        return ()
    items, seen = [], set()
    for n, value in enumerate(raw):
        path = f"symbols.{n}"
        item = check.section(value, path, f"{n + 1}번째 종목", {"symbol", "name"})
        symbol, name = item.get("symbol"), item.get("name")
        if "symbol" in item:
            if not isinstance(symbol, str) or not SYMBOL_RE[check.market].fullmatch(symbol):
                check.fail(f"{path}.symbol", f"종목 코드: {_SYMBOL_HELP[check.market]} 형식이어야 합니다. "
                                             f"(입력값: {_shown(symbol)})")
            elif symbol in seen:
                check.fail(f"{path}.symbol", f"종목 코드: 같은 종목({symbol})이 두 번 들어 있습니다.")
            else:
                seen.add(symbol)
        if "name" in item and (not isinstance(name, str) or len(name) > 100 or _has_control(name)):
            check.fail(f"{path}.name", "종목 이름: 100자 이하의 글자여야 합니다.")
        items.append(SymbolItem(symbol, name))
    return tuple(items)


def _check_methods(check: _Checker, methods: dict[str, Switch], bar: str) -> None:
    """값끼리의 관계와 우선순위 겹침. 값 하나하나가 모두 맞을 때만 봅니다."""
    used: dict[int, str] = {}
    for key, switch in methods.items():
        spec = METHODS[key].spec
        whole = len(switch.params) == len(spec.params) and None not in switch.params.values()
        if whole and bar in BAR_SECONDS:
            for param, message in spec.check_params(switch.params, BAR_SECONDS[bar] // 60):
                label = next(s.label for s in spec.params if s.key == param)
                check.fail(f"methods.{key}.params.{param}", f"{spec.name} - {label}: {message}")
        if switch.on and switch.priority is not None:
            other = used.setdefault(switch.priority, spec.name)
            if other != spec.name:
                check.fail(f"methods.{key}.priority",
                           f"{spec.name} - 우선순위: '{other}' 기법과 같은 숫자({switch.priority})입니다. 서로 다르게 정해 주세요.")


def _check_real_limits(check: _Checker, raw: object) -> RealLimits | None:
    name = "실거래 한도"
    item = check.section(raw, "real_limits", name,
                         {"budget_total", "max_order_amount", "allow_shared_symbols", "emergency_stop"})
    if any(e.path.startswith("real_limits") for e in check.errors):
        return None
    amounts = []
    for key, label, top in (("budget_total", "봇에게 맡길 총액", _MAX_BUDGET),
                            ("max_order_amount", "1회 최대 금액", MAX_ORDER_AMOUNT[check.market])):
        value = item[key]
        if not _is_number(value, False) or not 0 < value <= top:
            check.fail(f"real_limits.{key}", f"{label}: 0보다 크고 {top:,} 이하인 숫자여야 합니다. "
                                             f"(입력값: {_shown(value)})")
        amounts.append(value)
    shared = check.flag(item["allow_shared_symbols"], "real_limits.allow_shared_symbols", "내가 가진 종목도 봇이 사기")
    emergency = check.params(_EMERGENCY, item["emergency_stop"], "real_limits.emergency_stop", "")
    if len(emergency) != len(_EMERGENCY):
        return None
    return RealLimits(amounts[0], amounts[1], shared, EmergencyStop(**emergency))


def validate_config(raw: object) -> tuple[AccountConfig | None, list[FieldError]]:
    """(설정, []) 또는 (None, 틀린 칸 목록)."""
    market = raw.get("market") if isinstance(raw, dict) else None
    kind = raw.get("kind") if isinstance(raw, dict) else None
    known = isinstance(market, str) and market in MARKETS and isinstance(kind, str) and kind in _ID
    check = _Checker(market if known else "US")
    keys = {"schema", "id", "kind", "name", "market", "created_at", "archived", "rev", "bar", "symbols", "methods",
            "filters", "guards", "limits", "cost", "notify"} | ({"real_limits"} if kind == "real" else set())
    raw = check.section(raw, "", "계좌 설정", keys)
    if not known:
        check.fail("market", "시장과 계좌 종류: 시장은 US(미국)·KR(국내), 종류는 가상·실거래만 쓸 수 있습니다.")
    if check.errors:
        return None, check.errors           # 큰 틀이 틀리면 안쪽 검사는 뜻이 없습니다

    if not _is_number(raw["schema"], True) or raw["schema"] != SCHEMA:
        check.fail("schema", f"설정 형식 번호가 다릅니다. (입력값: {_shown(raw['schema'])})")
    if not isinstance(raw["id"], str) or not _ID[kind].fullmatch(raw["id"]):
        check.fail("id", "계좌 번호의 형식이 올바르지 않습니다.")
    name = _check_name(check, raw["name"])
    created_at = check.whole(raw["created_at"], 0, "created_at", "만든 시각")
    archived = check.flag(raw["archived"], "archived", "보관")
    rev = check.whole(raw["rev"], 1, "rev", "저장 번호")
    bar = raw["bar"]
    if not isinstance(bar, str) or bar not in BAR_SECONDS:
        check.fail("bar", f"판단 봉: {', '.join(BAR_SECONDS)} 중에서 골라 주세요. (입력값: {_shown(bar)})")
        bar = ""
    symbols = _check_symbols(check, raw["symbols"])
    methods = check.switches(raw["methods"], "methods", "기법", {k: m.spec for k, m in METHODS.items()}, True)
    _check_methods(check, methods, bar)
    filters = check.switches(raw["filters"], "filters", "거르개", {k: f.spec for k, f in FILTERS.items()})
    guards = check.switches(raw["guards"], "guards", "파는 이유", GUARDS)
    limits = check.params(LIMIT_SPECS, raw["limits"], "limits", "")
    cost = check.params(COST_SPECS, raw["cost"], "cost", "")
    notify = raw["notify"]
    if not isinstance(notify, str) or notify not in NOTIFY:
        check.fail("notify", f"알림: {', '.join(NOTIFY.values())} 중에서 골라 주세요. (입력값: {_shown(notify)})")

    real_limits = None
    if kind == "real":
        real_limits = _check_real_limits(check, raw["real_limits"])
        if notify != "trades":
            check.fail("notify", "알림: 실거래에서는 '체결마다'만 쓸 수 있습니다.")
        if "stop_loss" in guards and guards["stop_loss"].on is False:
            check.fail("guards.stop_loss.on", "손절: 실거래에서는 끌 수 없습니다.")
    if check.errors:
        return None, check.errors
    return AccountConfig(SCHEMA, raw["id"], kind, name, market, created_at, archived, rev, bar, symbols, methods, filters,
                         guards, Limits(**limits), Cost(**cost), notify, real_limits), []


# ---------------------------------------------------------------- 위험이 커지는 변경 (설계 9.2장)
def _state(switches: Mapping[str, Switch], key: str, specs: tuple[ParamSpec, ...], market: str) -> tuple[bool, Mapping]:
    """(켜짐, 값). 설정에 없으면 꺼져 있고 기본값인 것으로 봅니다."""
    switch = switches.get(key)
    return (False, default_params(specs, market)) if switch is None else (switch.on, switch.params)


def _changes(specs: tuple[ParamSpec, ...], old: Mapping, new: Mapping, market: str) -> list[str]:
    def shown(spec: ParamSpec, value: object) -> str:
        if spec.kind == "choice":
            return dict(spec.choices_for(market))[value]
        return _shown(value) + spec.unit

    return [f"{s.label} {shown(s, old[s.key])} → {shown(s, new[s.key])}" for s in specs if old[s.key] != new[s.key]]


def risk_increases(old: AccountConfig, new: AccountConfig) -> list[str]:
    """비밀번호가 필요한 변경을 사용자에게 보여 줄 문장으로. 빈 목록 = 필요 없음.

    기법·거르개·지키기의 값은 어느 쪽이 더 위험한지 자동으로 알 수 없어, 손절 폭을 좁히는 것 말고는 모두 넣습니다.
    """
    out = []
    added = [s.name or s.symbol for s in new.symbols if s.symbol not in {o.symbol for o in old.symbols}]
    if added:
        out.append(f"종목 추가: {', '.join(added)}")
    if new.bar != old.bar:
        out.append(f"판단 봉 바꾸기: {old.bar} → {new.bar}")

    for key, method in METHODS.items():
        spec = method.spec
        was_on, was = _state(old.methods, key, spec.params, old.market)
        is_on, now = _state(new.methods, key, spec.params, new.market)
        if is_on and not was_on:
            out.append(f"기법 켜기: {spec.name}")
        out += [f"{spec.name} 값 바꾸기: {text}" for text in _changes(spec.params, was, now, new.market)]

    for title, specs, before, after in (("거르개", {k: f.spec for k, f in FILTERS.items()}, old.filters, new.filters),
                                        ("파는 이유", GUARDS, old.guards, new.guards)):
        for key, spec in specs.items():
            was_on, was = _state(before, key, spec.params, old.market)
            is_on, now = _state(after, key, spec.params, new.market)
            if was_on and not is_on:
                out.append(f"{title} 끄기: {spec.name}")
            elif was_on and key == "stop_loss":
                out += [f"손절 넓히기: {s.label} {was[s.key]}% → {now[s.key]}%" for s in spec.params
                        if now[s.key] > was[s.key]]
            elif was_on:
                out += [f"{spec.name} 값 바꾸기: {text}" for text in _changes(spec.params, was, now, new.market)]

    for spec in LIMIT_SPECS:
        was, now = getattr(old.limits, spec.key), getattr(new.limits, spec.key)
        if spec.key in ("cash_reserve_pct", "reprice_pct", "reprice_min_sec") and now < was:
            out.append(f"{spec.label} 줄이기: {was}{spec.unit} → {now}{spec.unit}")
        elif spec.key in ("max_positions", "position_pct", "daily_loss_pct", "orders_per_hour", "orders_per_day") \
                and now > was:
            out.append(f"{spec.label} 올리기: {was}{spec.unit} → {now}{spec.unit}")
    for spec in COST_SPECS:         # 실제보다 낮게 두면 손해인 가격을 본전으로 알고 팝니다
        was, now = getattr(old.cost, spec.key), getattr(new.cost, spec.key)
        if now < was:
            out.append(f"{spec.label} 낮추기: {was}{spec.unit} → {now}{spec.unit}")

    if old.real_limits is not None and new.real_limits is not None:
        was, now = old.real_limits, new.real_limits
        cash = partial(money, new.market)
        if now.budget_total > was.budget_total:
            out.append(f"봇에게 맡길 총액 올리기: {cash(was.budget_total)} → {cash(now.budget_total)}")
        if now.max_order_amount > was.max_order_amount:
            out.append(f"1회 최대 금액 올리기: {cash(was.max_order_amount)} → {cash(now.max_order_amount)}")
        if now.allow_shared_symbols and not was.allow_shared_symbols:
            out.append("내가 가진 종목도 봇이 사기 켜기")
        if was.emergency_stop.on and not now.emergency_stop.on:
            out.append("비상 손절 끄기")
        elif was.emergency_stop.on and now.emergency_stop.gap_pct > was.emergency_stop.gap_pct:
            out.append(f"비상 손절 간격 넓히기: {was.emergency_stop.gap_pct}% → {now.emergency_stop.gap_pct}%")
    return out
