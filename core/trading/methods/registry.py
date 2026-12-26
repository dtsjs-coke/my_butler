"""등록된 기법 목록. 여기 적힌 순서가 기본 우선순위이고, 화면에도 이 순서로 나옵니다."""
from __future__ import annotations

from dataclasses import dataclass

from core.trading.methods.base import Method
from core.trading.methods.daily import MacdTurn, MaTrend, NewHigh, Rsi2Dip, VolatilityBreakout
from core.trading.methods.intraday import BollingerReversion, OpeningRange, TrendPullback, VolumeBreakout
from core.trading.methods.swing_repeat import SwingRepeat
from core.trading.methods.vwap_reversion import VwapReversion

_ALL: tuple[Method, ...] = (
    VwapReversion(),
    BollingerReversion(),
    OpeningRange(),
    VolumeBreakout(),
    TrendPullback(),
    SwingRepeat(),
    MaTrend(),
    Rsi2Dip(),
    VolatilityBreakout(),
    NewHigh(),
    MacdTurn(),
)

METHODS: dict[str, Method] = {method.spec.id: method for method in _ALL}
if len(METHODS) != len(_ALL):
    raise RuntimeError("기법 id 가 겹칩니다")


@dataclass(frozen=True)
class Preset:
    """계좌를 만들 때 한 번에 켜는 기법 묶음."""
    id: str
    name: str
    text: str
    methods: tuple[str, ...]


PRESETS: tuple[Preset, ...] = (
    Preset("intraday_dip", "하루 안에 되돌림 노리기",
           "가격이 평소보다 내려갔을 때 사고 돌아오면 팝니다. 그날 안에 정리합니다.",
           ("vwap_reversion", "bollinger_reversion")),
    Preset("intraday_trend", "하루 안에 오르는 힘 따라가기",
           "오르는 힘이 보일 때 따라 삽니다. 그날 안에 정리합니다.",
           ("opening_range", "volume_breakout", "trend_pullback")),
    Preset("daily_trend", "며칠 이상 흐름 따라가기",
           "일봉으로 오르는 흐름을 보고 삽니다. 며칠 이상 들고 갈 수 있습니다.",
           ("ma_trend", "new_high", "macd_turn")),
    Preset("daily_dip", "며칠 안의 급한 하락 사기",
           "오르는 흐름의 종목이 급하게 내렸을 때 삽니다. 며칠 안에 파는 것을 노립니다.",
           ("rsi2_dip",)),
    Preset("swing", "사팔사팔",
           "오르면 팔고 내리면 다시 사기를 되풀이합니다. 밤을 넘겨 들고 갑니다.",
           ("swing_repeat",)),
)


def holds_overnight(method_id: str) -> bool:
    """밤을 넘겨 들고 가는 기법인지. 코드에서 사라진 기법으로 산 종목은 급히 팔지 않도록 True 로 봅니다."""
    method = METHODS.get(method_id)
    return True if method is None else method.spec.holds_overnight
