"""매매 엔진이 함께 쓰는 자료형, 상수, 가격 단위 (설계 2장).

- 시각은 모두 UTC epoch 초(int), 봉 시각은 '시작 시각'입니다. 한국 시각은 화면에서만 바꿉니다.
- 거래일은 그 시장 현지 날짜 'YYYY-MM-DD' 입니다. 봉 배열에는 day_number() 로 바꾼 정수를 넣습니다.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date
from functools import lru_cache
from typing import TYPE_CHECKING, Mapping, NamedTuple

import numpy as np

if TYPE_CHECKING:
    from core.trading.indicators import SymbolCtx

MARKETS = ("US", "KR")
BAR_SECONDS = {"1m": 60, "5m": 300, "15m": 900}
DAY_SECONDS = 86_400

# 사유 코드 전체 목록. 화면 문구는 서버가 reason 으로 따로 줍니다.
REASON_CODES = frozenset({
    "ENTRY", "NO_SIGNAL", "FILTERED", "NO_SLOT", "NO_CASH", "BELOW_ONE_SHARE", "REBUY_BLOCKED", "ONCE_PER_DAY",
    "ORDER_LIMIT", "BUY_PAUSED", "DAY_HALTED", "MARKET_CLOSED", "DATA_SHORT", "DATA_STALE", "DATA_UNTRUSTED",
    "USER_HOLDING", "WARNING_STOCK", "LOCKED", "HOLD", "METHOD_EXIT", "STOP_LOSS", "METHOD_STOP", "TRAILING_STOP",
    "TAKE_PROFIT", "MAX_HOLD", "FLATTEN", "DAILY_LOSS", "USER_SELL", "RESTART", "REPRICE", "CONFIG_INVALID",
})
# 손절로 판 것으로 세는 코드 ("오늘 손절한 종목은 오늘 다시 사지 않기"에 씀)
STOP_CODES = frozenset({"STOP_LOSS", "METHOD_STOP", "TRAILING_STOP"})
# 판단 봉·일봉을 믿을 수 없어 기법 계산을 건너뛰는 코드
DATA_CODES = frozenset({"DATA_SHORT", "DATA_STALE", "DATA_UNTRUSTED"})


@lru_cache(maxsize=4096)
def day_number(day: str) -> int:
    """거래일 'YYYY-MM-DD' → 정수. Bars.day 에 넣는 값과 같습니다. 다른 모양은 ValueError."""
    parsed = date.fromisoformat(day)
    if parsed.isoformat() != day:
        raise ValueError("날짜는 YYYY-MM-DD 모양이어야 합니다")
    return parsed.toordinal()


# ---------------------------------------------------------------- 가격 단위와 표시
_KR_TICKS = ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500))


def round_price(market: str, price: float, side: str) -> float:
    """주문할 수 있는 가격 단위로 맞춥니다.

    US: 1달러 이상은 소수 2자리, 미만은 4자리 반올림. KR: 호가 단위로 살 때 내림, 팔 때 올림.
    """
    if market == "KR":
        tick = next((unit for top, unit in _KR_TICKS if price < top), 1_000)
        steps = price / tick
        count = math.floor(steps + 1e-9) if side == "BUY" else math.ceil(steps - 1e-9)
        return float(count * tick)
    return round(price, 2 if price >= 1 else 4)


def money(market: str, value: float) -> str:
    """화면 문장에 넣을 금액. 예: $99.40, $0.0123, $5,000,000, 69,400원, −$12.30"""
    if value < 0:
        return "−" + money(market, -value)
    if market == "KR":
        return f"{value:,.0f}원"
    if value >= 100_000:
        return f"${value:,.0f}"
    if value >= 1:
        return f"${value:,.2f}"
    text = f"{value:,.4f}"              # 1달러 미만은 소수 4자리까지, 끝의 0은 2자리까지만 남깁니다
    return "$" + (text[:-2] if text.endswith("00") else text[:-1] if text.endswith("0") else text)


def money_unit(market: str) -> str:
    return "원" if market == "KR" else "$"


# ---------------------------------------------------------------- 시세
class Bar(NamedTuple):
    """체결 계산에 쓰는 봉 하나."""
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


@dataclass(frozen=True)
class Bars:
    """마감된 봉 묶음. 오래된 것부터."""
    t: np.ndarray            # int64, 시작 시각
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray
    day: np.ndarray          # int32, day_number(거래일). 오늘 누적 지표의 경계
    source: str              # "toss" | "yahoo" | "synthetic"


@dataclass(frozen=True)
class MarketDay:
    market: str
    date: str
    open_ts: int
    close_ts: int
    trade_end_ts: int        # 연속 거래가 끝나는 시각. US = close_ts, KR = close_ts - 10분(그 뒤는 종가 단일가)
    source: str = "rule"     # "toss" | "rule"


# ---------------------------------------------------------------- 판단 재료와 결과
@dataclass(frozen=True)
class Check:
    """화면 '지금 왜 안 사나'의 한 줄."""
    id: str
    label: str
    value: float | None
    target: float | None
    op: str                  # "<", "<=", ">", ">=", "=="
    ok: bool
    unit: str = ""           # "%", "$", "원", "분", ""
    note: str = ""           # 통과하지 못했을 때 사용자에게 보여 줄 문장


@dataclass(frozen=True)
class EntrySignal:
    kind: str                       # "limit" | "breakout"
    price: float | None             # limit: 지정가. breakout: 상한 지정가(None 이면 기준가×(1+cap_pct%))
    trigger_base: str = "price"     # breakout: "price" | "session_open"
    trigger: float = 0.0            # price: 기준가. session_open: 그날 시가에 더할 값
    cap_pct: float = 0.0
    strength: float = 0.0           # 같은 기법 안에서만 비교
    method_stop: float | None = None


@dataclass(frozen=True)
class EntryResult:
    checks: tuple[Check, ...]
    signal: EntrySignal | None
    reason: str


@dataclass(frozen=True)
class ExitResult:
    checks: tuple[Check, ...]
    action: str                     # "hold" | "limit" | "market"
    price: float | None
    reason: str


@dataclass
class Position:
    symbol: str
    qty: float
    entry_price: float              # 실제로 산 가격(미끄러짐 포함, 수수료 제외). 나눠 체결되면 평균
    entry_ts: int
    entry_day: str
    method_id: str
    method_stop: float | None
    high_since_entry: float
    bars_held: int = 0
    days_held: int = 0              # 산 날 뒤로 지난 거래일 수(산 날 = 0)
    cost_buy: float = 0.0           # 살 때 낸 수수료
    stop_price: float | None = None  # 마지막 판단(또는 산 순간)의 손절가. 다음 판단까지 체결 계산이 이 값을 씀
    stop_code: str | None = None
    last_price: float = 0.0         # 마지막으로 본 가격. 시세가 끊겼을 때 평가액 계산에 씀


@dataclass(frozen=True)
class LastExit:
    """종목마다 마지막으로 판 기록. 장부에서 다시 만들 수 있습니다."""
    method_id: str
    price: float
    ts: int
    day: str
    days_ago: int
    reason_code: str


@dataclass(frozen=True)
class PendingOrder:
    local_id: str
    symbol: str
    side: str                       # "BUY" | "SELL"
    kind: str                       # "limit" | "breakout" | "market"
    price: float | None
    trigger_base: str
    trigger: float
    qty: float
    filled: float
    placed_ts: int
    method_id: str
    reason_code: str
    reason: str = ""
    cap_pct: float = 0.0
    budget: float = 0.0             # 매수에 잡아 둔 돈(수수료 포함). 이보다 비싸게 체결되면 수량을 줄임
    stop_pct: float | None = None   # 산 봉에서 바로 쓸 손절 폭(%)
    method_stop: float | None = None


@dataclass(frozen=True)
class Intent:
    op: str                         # "place" | "replace" | "cancel" | "keep"
    symbol: str
    side: str
    kind: str
    qty: float
    price: float | None
    trigger_base: str
    trigger: float
    method_id: str
    reason_code: str
    reason: str
    replaces: str | None            # 대신하거나 취소하거나 그대로 둘 PendingOrder.local_id
    cap_pct: float = 0.0
    budget: float = 0.0
    stop_pct: float | None = None
    method_stop: float | None = None


@dataclass(frozen=True)
class SymbolDecision:
    symbol: str
    status: str                     # "holding" | "buying" | "waiting" | "blocked"
    reason_code: str
    reason: str
    checks: dict[str, tuple[Check, ...]]    # "method:<기법>", "filter:<기법>:<거르개>"
    chosen_method: str | None = None
    stop_price: float | None = None
    stop_code: str | None = None
    target_price: float | None = None


@dataclass(frozen=True)
class Decision:
    ts: int
    intents: tuple[Intent, ...]
    symbols: tuple[SymbolDecision, ...]
    account_code: str
    account_reason: str
    halt: str | None                # None | "day"(다음 거래일부터 다시) | "stop"(사용자가 다시 켤 때까지)


@dataclass
class AccountState:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    pending: dict[str, PendingOrder] = field(default_factory=dict)
    day: str = ""
    day_start_equity: float = 0.0
    day_halted: bool = False
    stopped_today: set[str] = field(default_factory=set)
    entered_today: set[tuple[str, str]] = field(default_factory=set)   # (종목, 기법)
    last_exit: dict[str, LastExit] = field(default_factory=dict)
    order_times: list[int] = field(default_factory=list)               # 새 주문 시각(최근 24시간)
    last_cycle_ts: int = 0
    ledger_seq: int = 0

    def copy(self) -> "AccountState":
        """안쪽 묶음까지 따로 가진 사본. 순수 함수들이 입력을 바꾸지 않으려고 씁니다."""
        return replace(
            self, positions={k: replace(p) for k, p in self.positions.items()}, pending=dict(self.pending),
            stopped_today=set(self.stopped_today), entered_today=set(self.entered_today),
            last_exit=dict(self.last_exit), order_times=list(self.order_times))


def state_to_dict(state: AccountState) -> dict:
    """state.json 에 저장할 모양(집합은 정렬한 목록으로)."""
    out = asdict(state)
    out["stopped_today"] = sorted(state.stopped_today)
    out["entered_today"] = sorted([list(pair) for pair in state.entered_today])
    return out


def state_from_dict(raw: dict) -> AccountState:
    """state_to_dict 의 반대. 모양이 다르면 ValueError (부르는 쪽이 장부에서 다시 만듭니다)."""
    try:
        if set(raw) != {f.name for f in fields(AccountState)}:
            raise ValueError("칸 이름이 다릅니다")
        data = dict(raw)
        data["positions"] = {k: Position(**v) for k, v in raw["positions"].items()}
        data["pending"] = {k: PendingOrder(**v) for k, v in raw["pending"].items()}
        data["last_exit"] = {k: LastExit(**v) for k, v in raw["last_exit"].items()}
        data["stopped_today"] = set(raw["stopped_today"])
        data["entered_today"] = {(symbol, method) for symbol, method in raw["entered_today"]}
        data["order_times"] = list(raw["order_times"])
        return AccountState(**data)
    except (TypeError, KeyError, AttributeError, ValueError) as e:
        raise ValueError(f"계좌 상태 파일의 모양이 올바르지 않습니다: {e}") from None


@dataclass(frozen=True)
class SymbolView:
    ctx: "SymbolCtx | None"         # 판단 봉
    daily: "SymbolCtx | None"       # 전 거래일까지의 일봉
    last_price: float | None        # 믿을 수 없으면 None
    blocked_code: str | None = None  # WARNING_STOCK(거래정지 포함), USER_HOLDING, LOCKED, DATA_*


@dataclass(frozen=True)
class MarketView:
    now: int                        # 주문이 살아 있게 될 봉의 시작 시각
    day: MarketDay
    symbols: dict[str, SymbolView]
    index_daily: "SymbolCtx | None" = None


@dataclass(frozen=True)
class RunFlags:
    buy_paused: bool = False
    config_error: str | None = None
    sell_now: frozenset[str] = frozenset()   # 사용자가 "팔기"를 누른 종목. 다 팔리면 실행기가 뺀다


# ---------------------------------------------------------------- 계좌 설정 (검사는 config_schema.py)
@dataclass(frozen=True)
class Cost:
    fee_buy_pct: float = 0.0
    fee_sell_pct: float = 0.0
    tax_sell_pct: float = 0.0
    slippage_side_pct: float = 0.0
    limit_fill_buffer_pct: float = 0.0


@dataclass(frozen=True)
class SymbolItem:
    symbol: str
    name: str


@dataclass(frozen=True)
class Switch:
    """켜고 끄는 것 하나(기법·거르개·지키기). priority 는 기법만 씁니다."""
    on: bool
    params: Mapping[str, object]
    priority: int | None = None


@dataclass(frozen=True)
class Limits:
    max_positions: int
    position_pct: float
    cash_reserve_pct: float
    daily_loss_pct: float
    orders_per_hour: int
    orders_per_day: int
    reprice_pct: float
    reprice_min_sec: int


@dataclass(frozen=True)
class EmergencyStop:
    on: bool
    gap_pct: float


@dataclass(frozen=True)
class RealLimits:
    budget_total: float
    max_order_amount: float
    allow_shared_symbols: bool
    emergency_stop: EmergencyStop


@dataclass(frozen=True)
class AccountConfig:
    schema: int
    id: str
    kind: str                       # "paper" | "real"
    name: str
    market: str
    created_at: int
    archived: bool
    rev: int
    bar: str
    symbols: tuple[SymbolItem, ...]
    methods: Mapping[str, Switch]
    filters: Mapping[str, Switch]
    guards: Mapping[str, Switch]
    limits: Limits
    cost: Cost
    notify: str
    real_limits: RealLimits | None = None

    def guard(self, guard_id: str) -> Mapping[str, object] | None:
        """켜진 지키기의 값. 꺼져 있거나 없으면 None."""
        switch = self.guards.get(guard_id)
        return switch.params if switch is not None and switch.on else None

    def to_dict(self) -> dict:
        """account.json 에 저장할 모양. validate_config 에 다시 넣으면 같은 설정이 됩니다."""
        out = asdict(self)
        out["symbols"] = list(out["symbols"])
        for section in ("filters", "guards"):
            for switch in out[section].values():
                del switch["priority"]
        if self.real_limits is None:
            del out["real_limits"]
        return out
