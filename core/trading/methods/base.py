"""기법의 공통 모양 (설계 5장).

[기법 하나를 추가하는 방법] 본보기: vwap_reversion.py
1. 클래스를 만들고 spec = MethodSpec(...) 에 이름, 값 목록(ParamSpec), 설명 문장을 적습니다.
2. entry(): 살 조건을 Check 로 만듭니다. 하나라도 틀리면 no_entry(checks), 모두 맞으면 EntryResult(checks, 신호, 이유).
3. exit(): 팔 조건을 Check 로 만들고 hold(...) 또는 ExitResult(checks, "limit"/"market", 가격, 이유).
4. registry.py 의 목록에 객체를 넣습니다. 설정 검사, 화면 목록, 공통 시험이 저절로 따라옵니다.

[지킬 것]
- 값은 x(SymbolCtx)의 함수로만 꺼냅니다. 시계, 파일, 난수, 객체에 값 저장(self.x = …)은 쓰지 않습니다.
- 지표는 자료가 모자라면 None 입니다. 계산하기 전에 확인하고 data_short(...) 검사를 넣어 돌려줍니다.
- 가격 단위 맞추기, 수량, 손절, 거르개, 하루 한 번(once_per_day)은 엔진이 합니다. 기법에서 하지 않습니다.
- Check.note 와 reason 은 사용자가 그대로 읽습니다. 쉬운 한글로 쓰고 금액은 money(x.market, 값)으로 적습니다.
  주문 가격은 엔진이 뒤에 붙이므로 reason 에 적지 않습니다.
- 일봉 기법(timeframe="daily")의 x 는 전 거래일까지의 일봉입니다. x.c() 가 어제 종가입니다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, Protocol

from core.trading.indicators import SymbolCtx
from core.trading.models import Check, Cost, EntryResult, ExitResult, LastExit, MarketDay, Position

DATA_SHORT_ID = "data_short"        # 이 id 의 검사가 실패하면 엔진이 사유 코드를 DATA_SHORT 로 정합니다


@dataclass(frozen=True)
class ParamSpec:
    """설정값 하나. default 와 choices 는 시장마다 다르면 {"US": …, "KR": …} 로 적습니다."""
    key: str
    label: str
    kind: str                       # "float" | "int" | "bool" | "choice"
    default: object
    min: float = 0
    max: float = 0
    step: float = 1
    help: str = ""
    unit: str = ""
    choices: object = ()            # kind="choice": ((값, 화면 이름), …)

    def default_for(self, market: str) -> object:
        return self.default[market] if isinstance(self.default, dict) else self.default

    def choices_for(self, market: str) -> tuple:
        return self.choices[market] if isinstance(self.choices, dict) else self.choices


def _no_rules(params: Mapping, bar_minutes: int) -> list[tuple[str, str]]:
    return []


@dataclass(frozen=True)
class MethodSpec:
    id: str
    name: str
    timeframe: str                  # "intraday" | "daily"
    family: str                     # "reversal"(되돌림) | "trend"(추세·돌파)
    holds_overnight: bool           # 밤을 넘겨 들고 가는 기법
    params: tuple[ParamSpec, ...]
    needs_bars: Callable[[Mapping], int]     # 계산에 필요한 봉 수(시세를 받는 쪽이 준비할 양)
    summary: str
    how_buy: str
    how_sell: str
    good_when: str
    bad_when: str
    once_per_day: bool = False
    skip_filters: tuple[str, ...] = ()
    # 값끼리의 관계 검사. (값 묶음, 판단 봉 분) -> [(값 이름, 틀린 이유), …]
    check_params: Callable[[Mapping, int], list[tuple[str, str]]] = _no_rules


class Method(Protocol):
    spec: MethodSpec

    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult: ...

    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult: ...


def default_params(specs: tuple[ParamSpec, ...], market: str) -> dict:
    return {spec.key: spec.default_for(market) for spec in specs}


def slow_above_fast(params: Mapping, bar_minutes: int) -> list[tuple[str, str]]:
    """fast·slow 를 쓰는 기법의 check_params."""
    if params["fast"] >= params["slow"]:
        return [("slow", f"빠른 쪽 기간({params['fast']})보다 커야 합니다. (입력값: {params['slow']})")]
    return []


def data_short(note: str) -> Check:
    """자료가 모자라 계산하지 못했다는 검사 줄."""
    return Check(DATA_SHORT_ID, "계산할 자료", None, None, ">=", False, note=note)


def first_failure(checks: tuple[Check, ...]) -> Check | None:
    return next((check for check in checks if not check.ok), None)


def no_entry(*checks: Check) -> EntryResult:
    """사지 않음. 이유는 처음 틀린 검사의 문장입니다."""
    failed = first_failure(checks)
    return EntryResult(checks, None, failed.note if failed else "")


def hold(*checks: Check) -> ExitResult:
    """팔지 않고 기다림. 이유는 처음 틀린 검사의 문장입니다."""
    failed = first_failure(checks)
    return ExitResult(checks, "hold", None, failed.note if failed else "")
