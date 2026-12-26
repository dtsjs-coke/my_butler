# 주식 기능 개편 상세 설계 (계좌 단위 다종목 매매 · 판단 원리 · 백테스트)

## 0. 새 세션용 빠른 안내

- **상태(2026-12-24)**: 1A(판단·체결·장부·설정 검사), 1B(기법 11개·거르개 5개), 1C(토스 연결) 구현됨. 토스 연결은 옛 `core/vwap/broker.py` 가 이미 쓰고, 나머지는 아직 아무 데서도 부르지 않는다. 옛 `core/vwap/` 이 운영 코드다.
- **한 판단 주기**: `begin_day` → `decide` → `accept` → (다음 봉) `fills.step_account` → `ledger.record`. 앞의 넷은 순수 함수다. 가상 실행기와 기법 시험은 이 함수들을 그대로 부르고 따로 만들지 않는다.
- **결정 기록**: ADR-0020(판단 엔진·기법), 0021(계좌·옛 봇 대체), 0022(토스 연결·시세), 0023(판단 원리 격리), 0024(실거래 안전), 0025(백테스트).
- **구현 순서와 파일 소유**: 14장. 시험 목록: 13장. 확인하지 못한 것: 15장.
- **이 문서의 규칙**: 공개 저장소다. 실제 매매 종목·비중·잔고·성적을 이 문서, 코드 주석, 시험 자료에 적지 않는다. 예시 종목은 `AAA`, `BBB` 를 쓴다.
- **정직하게 알릴 것**: 지금까지 시험한 어떤 기법도 비용을 뺀 뒤 꾸준히 버는 것이 확인되지 않았다(ADR-0006). 기법을 고르는 화면, 시험 결과, 판단 원리 페이지에 같은 뜻의 문구를 항상 보여 준다.

## 1. 개념과 전체 구조

계좌 = **돈 + 종목 목록 + 기법/거르개/지키기 스위치 + 한도**. 가상 계좌 여러 개와 실제 계좌 1개가 같은 구조다. 한 계좌는 한 시장만 다룬다(`US`=USD, `KR`=KRW).

| 말 | 뜻 | 코드 이름 |
|---|---|---|
| 기법 | 사는 이유(와 그 기법의 파는 이유) | `Method` |
| 거르개 | 사지 않을 이유. 파는 것은 막지 않는다 | `Filter` |
| 지키기 | 기법과 상관없이 파는 이유(손절, 익절 등) | `Guard` |
| 주문 의도 | "이 가격에 사고 싶다"는 판단 결과. 아직 주문이 아님 | `Intent` |
| 장부 | 돈과 주식이 움직인 기록. 추가만 한다 | `ledger.jsonl` |

```
시세(market_data) ─→ MarketView ─┐
계좌 설정(config) ───────────────┼─→ decide()  ─→ Decision(의도 + 검사 목록 + 이유)
계좌 상태(state) ────────────────┘   순수 함수            │
                                      ┌──────────────────┼────────────────────┐
                                 기법 시험           가상 실행기          실거래 실행기
                                 fills.step()       fills.step()        토스 주문·체결 확인
                                 (판단 봉)          (1분봉)              (실제 체결)
```

판단은 한 곳(`decide`)에만 있다. 실행기는 의도를 체결로 바꾸는 방법만 다르다. **실행기에 매매 조건을 추가하지 않는다.**

### 1.1 파일 배치

```
core/trading/
  models.py         자료형, 상수, 사유 코드
  config_schema.py  계좌 설정 기본값·범위 검사, 위험이 커지는 변경 찾기
  storage.py        원자적 JSON 저장, JSONL 추가·읽기
  market_time.py    거래일·정규장 시각
  indicators.py     지표 배열(numpy)과 SymbolCtx
  methods/{base,intraday,daily,registry}.py
  filters.py  guards.py  engine.py  fills.py  ledger.py
  toss_client.py    토스 연결 1개
  market_data.py    봉·현재가·환율·종목 이름
  accounts.py       계좌 저장소
  paper_runner.py   가상 실행기
  live_orders.py  live_runner.py  live_preflight.py  live_lease.py  legacy_import.py
  notify.py  status.py
  lab/{dca,swing,method_test,metrics,worker,job,results}.py
api/trading_api.py  api/trading_pages.py  api/principles.py  api/origin_guard.py
api/templates/{principles,trading_home,trading_real,trading_paper,trading_lab,trading_help}.html
api/static/trading/{common,home,real,paper,lab,principles,principles-data}.js
scripts/build_principles_data.py
```

**import 규칙** (시험으로 확인): `models, indicators, methods, filters, guards, engine, fills, ledger, lab/*`(`job` 제외)는 표준 라이브러리와 numpy 만 쓴다. `requests`, `dotenv`, `config`, `core.vwap`, 그리고 바깥과 이어지는 파일(`toss_client`, `market_data`, `accounts`, `*_runner`, `live_*`, `notify`, `status`, `lab/job` 등. 목록은 `test_trading_engine.py` 의 `CONNECTED_FILES`)을 import 하지 않는다. pandas 는 새 코드 어디에서도 쓰지 않는다(S9 시작 시간과 메모리).

## 2. 자료형 (`models.py`)

시각은 모두 **UTC epoch 초(int)**, 거래일은 그 시장 현지 날짜 `YYYY-MM-DD` 문자열이다. 표시할 때만 KST 로 바꾼다. 봉 시각은 **시작 시각**으로 통일한다.

```python
@dataclass(frozen=True)
class Bars:                       # 마감된 봉만, 오래된 것부터
    t: np.ndarray                 # int64, 시작 시각
    o: np.ndarray; h: np.ndarray; l: np.ndarray; c: np.ndarray; v: np.ndarray   # float64
    day: np.ndarray               # 거래일 번호(int32) = models.day_number("YYYY-MM-DD"). 오늘 누적 지표의 경계
    source: str                   # "toss" | "yahoo" | "synthetic"

@dataclass(frozen=True)
class MarketDay:
    market: str; date: str; open_ts: int; close_ts: int
    trade_end_ts: int             # 연속 거래가 끝나는 시각. US = close_ts, KR = close_ts - 10분(그 뒤는 종가 단일가)
    source: str                   # "toss" | "rule"

@dataclass(frozen=True)
class Check:                      # 화면 "지금 왜 안 사나"의 한 줄
    id: str; label: str           # "price_below_vwap", "현재가가 VWAP 아래"
    value: float | None; target: float | None; op: str    # "<", "<=", ">", ">=", "=="
    ok: bool; unit: str = ""      # "%", "$", "원", "분", ""
    note: str = ""                # 통과하지 못했을 때 사용자에게 보여 줄 문장

@dataclass(frozen=True)
class EntrySignal:
    kind: str                     # "limit" | "breakout"
    price: float | None           # limit: 지정가. breakout: 상한 지정가(None 이면 trigger*(1+cap_pct))
    trigger_base: str = "price"   # breakout: "price" | "session_open"
    trigger: float = 0.0          # price: 기준가. session_open: 그날 시가에 더할 값
    cap_pct: float = 0.0
    strength: float = 0.0         # 같은 기법 안에서만 비교
    method_stop: float | None = None

@dataclass(frozen=True)
class EntryResult: checks: tuple[Check, ...]; signal: EntrySignal | None; reason: str
@dataclass(frozen=True)
class ExitResult:  checks: tuple[Check, ...]; action: str; price: float | None; reason: str
                                  # action: "hold" | "limit" | "market"

@dataclass
class Position:
    symbol: str; qty: float; entry_price: float; entry_ts: int; entry_day: str
    method_id: str; method_stop: float | None
    high_since_entry: float; bars_held: int; days_held: int   # days_held: 산 날 = 0
    cost_buy: float               # 살 때 낸 수수료
    stop_price: float | None; stop_code: str | None   # 마지막 판단(또는 산 순간)의 손절가. 다음 판단까지 체결 계산이 씀
    last_price: float             # 마지막으로 본 가격. 시세가 끊겼을 때 평가액 계산에 씀

@dataclass(frozen=True)
class LastExit:                   # 종목마다 마지막으로 판 기록. 장부에서 다시 만들 수 있다
    method_id: str; price: float; ts: int; day: str; days_ago: int; reason_code: str

@dataclass(frozen=True)
class PendingOrder:
    local_id: str; symbol: str; side: str; kind: str; price: float | None
    trigger_base: str; trigger: float; qty: float; filled: float
    placed_ts: int; method_id: str; reason_code: str; reason: str
    cap_pct: float; budget: float                     # budget: 매수에 잡아 둔 돈(수수료·미끄러짐 포함)
    stop_pct: float | None; method_stop: float | None # 산 봉에서 바로 쓸 손절

@dataclass(frozen=True)
class Intent:
    op: str                       # "place" | "replace" | "cancel" | "keep"
    symbol: str; side: str        # "BUY" | "SELL"
    kind: str                     # "limit" | "breakout" | "market"
    qty: float; price: float | None
    trigger_base: str; trigger: float
    method_id: str; reason_code: str; reason: str
    replaces: str | None          # 대신하거나 취소하거나 그대로 둘 PendingOrder.local_id
    cap_pct: float; budget: float; stop_pct: float | None; method_stop: float | None   # PendingOrder 로 그대로 넘어감

@dataclass(frozen=True)
class SymbolDecision:
    symbol: str; status: str      # "holding" | "buying" | "waiting" | "blocked"
    reason_code: str; reason: str
    checks: dict[str, tuple[Check, ...]]   # "method:<기법>", "filter:<기법>:<거르개>" (같은 거르개도 기법마다 결과가 다름)
    chosen_method: str | None; stop_price: float | None; stop_code: str | None; target_price: float | None

@dataclass(frozen=True)
class Decision:
    ts: int; intents: tuple[Intent, ...]; symbols: tuple[SymbolDecision, ...]
    account_code: str; account_reason: str; halt: str | None     # None | "day" | "stop"

@dataclass
class AccountState:
    cash: float; positions: dict[str, Position]; pending: dict[str, PendingOrder]
    day: str; day_start_equity: float; day_halted: bool
    stopped_today: set[str]       # 오늘 손절한 종목
    entered_today: set[tuple[str, str]]     # (종목, 기법)
    last_exit: dict[str, LastExit]
    order_times: list[int]        # 새 주문 시각(최근 24시간)
    last_cycle_ts: int; ledger_seq: int

@dataclass(frozen=True)
class SymbolView:
    ctx: "SymbolCtx"              # 판단 봉
    daily: "SymbolCtx"            # 전 거래일까지의 일봉
    last_price: float | None      # 믿을 수 없으면 None. 있으면 봉을 못 믿어도 손절 감시는 계속한다
    blocked_code: str | None      # WARNING_STOCK(거래정지 포함), USER_HOLDING, LOCKED, DATA_*

@dataclass(frozen=True)
class MarketView:
    now: int                      # 주문이 살아 있게 될 봉의 시작 시각
    day: MarketDay; symbols: dict[str, SymbolView]; index_daily: "SymbolCtx | None"
```

`state.json` 은 `state_to_dict`/`state_from_dict` 로만 쓰고 읽는다. 가격 단위(`round_price`)와 금액 표시(`money`)도 `models.py` 에 있다. **가격 단위는 `decide` 가 맞춘다**(가상과 실거래의 주문 가격이 같도록): US 는 1달러 이상 2자리·미만 4자리 반올림, KR 은 호가 단위로 매수 내림·매도 올림.

사유 코드(고정 목록, 화면 문구는 서버가 `reason` 으로 준다): `ENTRY`, `NO_SIGNAL`, `FILTERED`, `NO_SLOT`, `NO_CASH`, `BELOW_ONE_SHARE`, `REBUY_BLOCKED`, `ONCE_PER_DAY`, `ORDER_LIMIT`, `BUY_PAUSED`, `DAY_HALTED`, `MARKET_CLOSED`, `DATA_SHORT`, `DATA_STALE`, `DATA_UNTRUSTED`, `USER_HOLDING`, `WARNING_STOCK`, `LOCKED`, `HOLD`, `METHOD_EXIT`, `STOP_LOSS`, `METHOD_STOP`, `TRAILING_STOP`, `TAKE_PROFIT`, `MAX_HOLD`, `FLATTEN`, `DAILY_LOSS`, `RESTART`, `REPRICE`, `CONFIG_INVALID`.

## 3. 계좌 설정 (`config_schema.py`)

```json
{
  "schema": 1, "id": "p_1a2b3c4d", "kind": "paper", "name": "연습 1", "market": "US",
  "created_at": 1766570000, "archived": false, "rev": 7,
  "bar": "5m",
  "symbols": [{"symbol": "AAA", "name": "예시전자"}, {"symbol": "BBB", "name": "예시화학"}],
  "methods": {
    "vwap_reversion": {"on": true, "priority": 1,
      "params": {"n_pct": 1.0, "m_pct": 1.0, "use_band": false, "sigma": 2.0, "no_loss_take_profit": true}},
    "ma_trend": {"on": false, "priority": 2, "params": {"fast": 20, "slow": 60, "fresh_days": 5}}
  },
  "filters": {"adx": {"on": false, "params": {"period": 14, "reversal_max": 25, "trend_min": 20}}},
  "guards": {"stop_loss": {"on": true, "params": {"pct": 3.0, "overnight_pct": 8.0}}},
  "limits": {"max_positions": 3, "position_pct": 20, "cash_reserve_pct": 5, "daily_loss_pct": 5,
    "orders_per_hour": 20, "orders_per_day": 60, "reprice_pct": 0.3, "reprice_min_sec": 300},
  "cost": {"fee_buy_pct": 0.1, "fee_sell_pct": 0.1, "tax_sell_pct": 0.0,
    "slippage_side_pct": 0.025, "limit_fill_buffer_pct": 0.02},
  "notify": "summary"
}
```

`kind:"real"` 에는 `real_limits` 가 더 있다: `{"budget_total": 0, "max_order_amount": 0, "allow_shared_symbols": false, "emergency_stop": {"on": false, "gap_pct": 1.0}}`.

| 값 | 범위 | 기본 |
|---|---|---|
| `name` | 앞뒤 공백 제거 뒤 1~30자, 제어문자·줄바꿈 금지 | - |
| `bar` | `1m` `5m` `15m` | `5m` |
| `symbols` | 1~20개, 중복 금지, US `[A-Z]{1,5}([.\-][A-Z]{1,2})?`, KR `[0-9A-Z]{6}` 이고 숫자로 시작 | - |
| `priority` | 1~99 정수, 켠 기법끼리 중복 금지 | 등록 순서 |
| `max_positions` | 1~20 정수 | 3 |
| `position_pct` (한 종목에 쓸 비중) | 1~100 | 20 |
| `cash_reserve_pct` | 0~90 | 5 |
| `daily_loss_pct` | 0.5~20 | 5 |
| `orders_per_hour` / `orders_per_day` | 1~60 / 1~200 정수 | 20 / 60 |
| `reprice_pct` / `reprice_min_sec` | 0.05~5 / 60~3600 정수 | 0.3 / 300 |
| 수수료·세금·미끄러짐 | 0~2 | US: 0.1/0.1/0, KR: 0.015/0.015/0.20 |
| `budget_total`, `max_order_amount` (실거래) | 0 초과. 코드 상한: 1회 US $30,000 · KR 5,000만 원 | 직접 입력 |
| `notify` | `none` `summary` `trades` | 가상 `summary`, 실거래 `trades` 고정 |

**빠진 항목**: 기본이 꺼짐인 기법·거르개·지키기는 설정에 없으면 꺼진 것으로 본다(나중에 기법이 늘어도 옛 계좌를 그대로 쓰기 위함). 기본이 켜짐인 거르개·지키기와 그 밖의 칸은 없으면 거부한다(보호가 말없이 빠지지 않게).

`id` 는 서버가 정해 넣은 뒤 검사한다. 정수 칸은 `3.0` 도 받지 않는다. 고치는 것은 이름 앞뒤 공백을 지우는 것 하나뿐이다.

수수료 기본값은 화면에 "내 수수료와 다를 수 있으니 직접 확인" 표시를 붙인다. 토스 키가 있으면 `/commissions` 값을 보여 주고 버튼으로 채운다.

```python
def default_config(kind: str, market: str) -> dict
def validate_config(raw: object) -> tuple[AccountConfig | None, list[FieldError]]   # 모르는 키는 거부, 자동 보정 없음
def risk_increases(old: AccountConfig, new: AccountConfig) -> list[str]             # 비밀번호가 필요한 변경 목록
```

`FieldError(path, message)`. NaN·무한대·bool 을 숫자로 받지 않는다. 저장·시작·매 주기에서 같은 `validate_config` 를 쓴다(ADR-0018 계승).

## 4. 지표와 문맥 (`indicators.py`)

```python
class SymbolCtx:
    def __init__(self, bars: Bars, i: int, day: MarketDay, cache: dict | None = None)
                                  # i = 마지막 마감 봉 위치(-1 = 없음), day = 판단하는 거래일
    def o/h/l/c/v(self, back: int = 0) -> float | None
    def sma(self, n, back=0); ema(n, back=0); std(n, back=0)             # std 는 ddof=0
    def rsi(self, n, back=0); adx(n, back=0); macd(f, s, g, back=0) -> tuple | None
    def highest(self, n, back=1); lowest(n, back=1)                      # back=1: 지금 봉 제외
    def avg_volume(self, n, back=1); avg_value(n, back=1)
    def vwap(self, back=0); vwap_sd(back=0)
    def session_bars(self) -> int; session_range(minutes, now) -> tuple[float, float] | None   # 그 시간이 다 지나기 전 None
    def days_since(self, day: str) -> int                                # 일봉으로 지난 거래일 세기
    market, day                                                          # money(x.market, 값) 으로 문장을 만든다
```

- `back` 이 음수면 `ValueError`. 앞날을 볼 방법이 없다. 자료가 모자라면 `None` 이고, 기법은 `DATA_SHORT` 검사를 실패로 넣는다.
- 지표 배열은 전체를 한 번만 계산해 `cache` 에 둔다(키: 지표 이름과 값). 백테스트는 `i` 만 옮긴다. 모든 배열은 과거 값만 쓰므로 뒤를 잘라 내고 다시 계산해도 같아야 한다(시험 E-1).
- 수식: `EMA` α=2/(n+1). `RSI`·`ADX` 는 Wilder α=1/n 이며 옛 코드와 같게 첫 값부터 이어 계산한다(pandas `ewm(alpha=1/n, adjust=False)` 와 같은 값). 평균 하락이 0이면 RSI 100, 전혀 움직이지 않았으면 50. 시작점의 영향이 1% 아래로 줄 때까지 값을 내지 않는다: `RSI`·`ADX` 는 봉 `5n` 개, 두 배 빨리 줄어드는 `EMA` 는 `3n` 개, `MACD` 는 `3×(slow+signal)` 개부터.
- 오늘 누적하는 지표(`vwap`, `vwap_sd`, `session_range`, `session_bars`)는 마지막 봉의 거래일이 판단하는 날과 다르면 `None`(또는 0)이다. 장이 막 열린 때 어제 값을 쓰지 않게 한다. 오늘 첫 봉이 장 시작보다 5분 이상 늦게 시작해도(앞부분을 못 받음) 마찬가지다.
- `VWAP_t = Σ(C·V)/ΣV`, `SD_t = sqrt(Σ V·(C−VWAP_t)²/ΣV)`. 정규장 시작부터 누적한다(옛 `VwapStrategy` 와 같은 식, ADR-0006 이후 유지).
- 준비 봉: 판단 봉 400개, 일봉 300개. 켠 기법이나 켠 거르개의 `needs_bars(값)` 이 더 크면 그만큼 받는다(아니면 계속 `DATA_SHORT` 다). 개수는 `engine.needed_bars(cfg, 산 기법들) -> (판단 봉, 일봉)` 하나로 정하고 가상·실거래·기법 시험이 모두 이것을 쓴다. EMA·Wilder 는 시작점에 따라 아주 조금 달라지므로, 가상과 시험을 맞춰 보는 시험에서는 같은 시작 봉을 준다.

## 5. 기법·거르개·지키기

```python
@dataclass(frozen=True)
class ParamSpec: key: str; label: str; kind: str; default: object; min: float; max: float; step: float; help: str
                 unit: str; choices: object      # kind: "float" | "int" | "bool" | "choice". 시장마다 다르면 {"US": …, "KR": …}
@dataclass(frozen=True)
class MethodSpec:
    id: str; name: str; timeframe: str          # "intraday" | "daily"
    family: str                                 # "reversal"(되돌림) | "trend"(추세·돌파)
    holds_overnight: bool                       # 밤을 넘겨 들고 가는 기법. 일봉 기법과 사팔사팔은 True
    params: tuple[ParamSpec, ...]; once_per_day: bool; needs_bars: Callable[[Mapping], int]
    summary: str; how_buy: str; how_sell: str; good_when: str; bad_when: str
    skip_filters: tuple[str, ...]; check_params: Callable       # 값끼리의 관계 검사(fast < slow 등)

class Method(Protocol):
    spec: MethodSpec
    def entry(self, x: SymbolCtx, p: Mapping, day: MarketDay, now: int, last: LastExit | None) -> EntryResult
    def exit(self, x: SymbolCtx, p: Mapping, pos: Position, cost: Cost) -> ExitResult

METHODS: dict[str, Method]                      # registry.py. 등록 순서가 기본 우선순위
PRESETS: tuple[Preset, ...]                     # registry.py. Preset(id, name, text, methods). 계좌를 만들 때 한 번에 켜는 묶음
```

일봉 기법은 `x` 로 `SymbolView.daily` 를 받는다. 아래 `d` 는 전 거래일, `t` 는 방금 마감된 봉이다. 기법을 꺼도 그 기법으로 산 종목의 `exit` 는 계속 돈다. 꺼짐은 새로 사기만 막는다.

`본전 = 산 가격 × (1+매수 수수료) / (1−매도 수수료−세금)` (`fills.breakeven_price`). "본전보다 싸게 익절하지 않기"는 지정가 매도 가격을 `max(목표, 본전)` 으로 올린다. 손절은 막지 않는다.

**묶음**(`PRESETS`, 순서대로): `intraday_dip` 하루 안에 되돌림 노리기(`vwap_reversion`, `bollinger_reversion`) / `intraday_trend` 하루 안에 오르는 힘 따라가기(`opening_range`, `volume_breakout`, `trend_pullback`) / `daily_trend` 며칠 이상 흐름 따라가기(`ma_trend`, `new_high`, `macd_turn`) / `daily_dip` 며칠 안의 급한 하락 사기(`rsi2_dip`) / `swing` 사팔사팔(`swing_repeat`). 설명은 한두 문장이고 수익을 약속하는 말을 쓰지 않는다. `volatility_breakout` 은 거의 매일 사고팔아 비용이 가장 많이 들기 때문에 어느 묶음에도 넣지 않는다. 쓰려면 따로 켠다.

### 5.1 장중 기법

**`vwap_reversion` VWAP 되돌림** (되돌림)
- 설명: VWAP 은 오늘 거래된 가격의 평균인데, 많이 거래된 가격을 더 크게 칩니다. 가격이 이 평균보다 일정 비율 아래로 내려오면 사 두고, 평균 근처로 돌아오면 팝니다. 크게 한쪽으로 움직이지 않고 오르내리는 날에 맞습니다. 하루 종일 내리는 날에는 떨어지는 도중에 사게 되므로 약합니다. N 은 얼마나 싸질 때 살지, M 은 평균보다 얼마나 위에서 팔지입니다.
- 살 때: `C_t < VWAP_t` → 지정가 `VWAP_t×(1−N%)`, 띠 사용이면 `VWAP_t − σ×SD_t`(0 이하이면 신호 없음). 세기 `(VWAP−C)/VWAP`.
- 팔 때: `C_t ≥ VWAP_t` → 지정가 `VWAP_t×(1+M%)`, 띠 사용이면 `VWAP_t + σ×SD_t`. 본전 규칙 적용.
- 값: `n_pct` 1.0 (0.05~20), `m_pct` 1.0 (0~20), `use_band` 꺼짐, `sigma` 2.0 (0.1~5), `no_loss_take_profit` 켜짐. 옛 설정은 N·M 에 0을 허용했다. 이관할 때 N 이 0.05 보다 작으면 저장하지 않고 알린다.

**`bollinger_reversion` 볼린저밴드 되돌림** (되돌림)
- 설명: 최근 가격의 평균선 위아래로 평소 흔들리는 폭만큼 띠를 그립니다. 가격이 아래 띠를 벗어났다가 다시 안으로 들어오면 삽니다. 가운데 평균선까지 돌아오면 팝니다. 떨어지는 중간이 아니라 되돌아온 것을 보고 사는 점이 VWAP 되돌림과 다릅니다. 띠를 따라 계속 내려가는 장에서는 여러 번 손절할 수 있습니다.
- `mid=SMA(n)`, `low=mid−k·STD(n)`. 살 때: `C_{t−1} < low_{t−1}` 이고 `C_t ≥ low_t` → 지정가 `C_t`. 세기 `(mid−C)/C`.
- 팔 때: 지정가 `mid_t`(본전 규칙 적용). 값: `n` 20 (5~100), `k` 2.0 (0.5~4), `no_loss_take_profit` 켜짐.

**`opening_range` 시초가 범위 돌파** (추세, 하루 한 번)
- 설명: 장이 열린 뒤 처음 몇 분의 가장 높은 가격과 낮은 가격을 기억합니다. 그 높은 가격을 넘으면 그날 힘이 위로 쏠렸다고 보고 삽니다. 처음 범위의 낮은 가격까지 내려오면 틀렸다고 보고 팝니다. 큰 소식이 있어 한 방향으로 가는 날에 맞습니다. 넘는 척하다가 돌아오는 날이 많아 자주 작은 손해가 납니다.
- `R` 분 동안의 고가 `OH`, 저가 `OL`. 장 시작 뒤 `R` 분~`until` 분 사이, `C_t ≤ OH×(1+buf%)` → 돌파 매수 기준가 `OH×(1+buf%)`, 상한 `기준가×(1+cap%)`, `method_stop=OL`. 세기 `V_t/평균V(20)`.
- 팔 때: 기법 매도 없음(손절선 `OL`, 지키기, 장 마감 정리). 값: `range_min` 30 (5~60, 봉 길이의 배수), `buffer_pct` 0.05 (0~1), `cap_pct` 0.2 (0.05~2), `until_min` 120 (range_min~330).

**`volume_breakout` 거래량 동반 돌파** (추세)
- 설명: 최근 가장 높았던 가격을 넘는데 거래량도 평소보다 크게 늘었을 때 삽니다. 사는 사람이 많이 붙은 상승만 고르려는 방법입니다. 최근 가장 낮은 가격 아래로 내려가면 팝니다. 강한 상승이 이어지는 날에 맞습니다. 장 시작과 끝에는 원래 거래량이 많아 잘못 사기 쉽습니다.
- 살 때: `C_t > highest(n)` 이고 `V_t ≥ mult×avg_volume(n)` → 지정가 `C_t×(1+chase%)`. 세기 `V_t/avg_volume`.
- 팔 때: `C_t < lowest(m)` → 시장가. 값: `n` 20 (5~100), `mult` 2.0 (1~10), `m` 10 (3~100), `chase_pct` 0.1 (0~1).

**`trend_pullback` 추세 눌림목** (추세)
- 설명: 오르는 흐름 안에서 잠깐 쉬어 갈 때 삽니다. 빠른 평균선이 느린 평균선 위에 있고, 가격이 빠른 평균선까지 내려왔다가 다시 오른 봉으로 끝나면 삽니다. 느린 평균선 아래로 내려가면 흐름이 끝났다고 보고 팝니다. 꾸준히 오르는 날에 맞고, 방향 없이 흔들리는 날에는 자주 틀립니다.
- 살 때: `EMAf_t>EMAs_t`, `EMAf_t>EMAf_{t−5}`, `C_t>VWAP_t`, `L_t ≤ EMAf_t×(1+touch%)`, `C_t ≥ EMAf_t`, `C_t>O_t` → 지정가 `C_t`. 세기 `(EMAf−EMAs)/EMAs`.
- 팔 때: `C_t < EMAs_t` → 시장가. 값: `fast` 20 (5~60), `slow` 60 (20~200, fast 보다 큼), `touch_pct` 0.1 (0~1).

**`swing_repeat` 사팔사팔** (되돌림, 밤을 넘김)
- 설명: 산 가격보다 정한 비율만큼 오르면 팔고, 판 가격보다 정한 비율만큼 내리면 다시 삽니다. 이 일을 되풀이합니다. 오르내림이 잦은 종목에 맞습니다. 판 뒤에 계속 오르면 다시 사지 못해 그냥 들고 있는 것보다 덜 벌 수 있습니다. 산 뒤에 계속 내리면 손절할 때까지 기다리게 됩니다.
- 살 때: 이 기법으로 판 적이 없으면 지정가 `C_t×(1+chase%)` 로 바로 산다. 판 적이 있으면(`last.method_id` 가 이 기법) 지정가 `last.price×(1−down%)`. `wait_days`>0 이고 `last.days_ago ≥ wait_days` 이거나, `chase_up_pct`>0 이고 `C_t ≥ last.price×(1+chase_up%)` 이면 `C_t×(1+chase%)` 로 다시 산다. 세기 0.
- 팔 때: 지정가 `산 가격×(1+up%)`, 전량. 값: `up_pct` 5 (0.5~100), `down_pct` 5 (0.5~50), `wait_days` 0=계속 기다림 (0~250), `chase_up_pct` 0=안 함 (0~100), `chase_pct` 0.1 (0~1).
- 사팔사팔 시험(10.2장)의 "전부 팔기" 규칙과 같은 거래가 나와야 한다. 시험 결과에서 이 기법을 켠 가상 계좌를 바로 만들 수 있게 한다.

### 5.2 일봉 기법

전 거래일까지의 일봉으로 정하고 오늘 정규장에서 주문한다. 모두 하루 한 번만 산다. "시가 근처 지정가"는 `C_d×(1+chase%)`, `chase_pct` 기본 0.5 (0~3)이다. 갭으로 크게 오르면 사지 않는다.

설명 문장에는 "신호", "포지션", "파라미터" 같은 말을 쓰지 않는다. `test_trading_engine.py` 가 등록된 모든 기법의 문장을 확인한다.

**`ma_trend` 이동평균 추세** (추세)
- 설명: 최근 평균 가격이 더 긴 기간의 평균 가격보다 높아지면 오르는 흐름이 시작됐다고 보고 삽니다. 다시 낮아지면 팝니다. 며칠에서 몇 달까지 들고 있을 수 있습니다. 크게 오르는 장에서 오래 버티는 것이 장점입니다. 옆으로 가는 장에서는 비싸게 사고 싸게 파는 일이 되풀이됩니다.
- 살 때: `SMAf_d>SMAs_d` 이고 최근 `fresh_days` 일 안에 위로 교차, `C_d>SMAf_d` → 시가 근처 지정가. 팔 때: `SMAf_d<SMAs_d` → 시장가. 세기 `(SMAf−SMAs)/SMAs`.
- 값: `fast` 20 (5~100), `slow` 60 (20~250, fast 보다 큼), `fresh_days` 5 (1~60), `chase_pct`.

**`rsi2_dip` 짧은 과매도** (되돌림)
- 설명: 오래 오르고 있는 종목이 며칠 사이 급하게 내렸을 때 삽니다. 긴 평균선 위에 있는지로 큰 흐름을 확인하고, 이틀짜리 RSI 로 급한 하락을 찾습니다. 짧은 평균선 위로 올라오면 팝니다. 오르는 흐름의 잠깐 하락에 맞습니다. 큰 하락이 시작되는 첫 며칠에도 똑같은 모습이라 사게 되는 것이 약점입니다.
- 살 때: `C_d>SMA(trend)` 이고 `RSI(n)_d < buy_below` → 시가 근처 지정가. 팔 때: `C_d>SMA(exit)` → 시장가. 세기 `buy_below−RSI`.
- 값: `n` 2 (2~5), `buy_below` 10 (1~30), `trend` 200 (50~250), `exit` 5 (3~20), `chase_pct`.

**`volatility_breakout` 변동성 돌파** (추세)
- 설명: 어제 하루 움직인 폭을 재고, 오늘 시가에서 그 폭의 일부만큼 오르면 삽니다. 다음 거래일 시가에 무조건 팝니다. 하루 이상 들고 가지 않아 단순합니다. 하루 힘이 다음 날 아침까지 이어지는 종목에 맞습니다. 거래가 잦아 비용이 많이 들고, 밤사이 나쁜 소식에 그대로 노출됩니다.
- 살 때: 돌파 매수, 기준가 `오늘 시가 + k×(H_d−L_d)`(`trigger_base="session_open"`), 상한 `×(1+cap%)`. 세기 `(H_d−L_d)/C_d`. 팔 때: `days_held ≥ 1` → 시장가.
- 값: `k` 0.5 (0.1~1.5), `cap_pct` 0.3 (0.05~2).

**`new_high` 신고가 돌파** (추세)
- 설명: 최근 며칠 중 가장 높은 가격을 넘으면 삽니다. 더 짧은 기간의 가장 낮은 가격 아래로 끝나면 팝니다. 이기는 횟수는 적어도 한 번 크게 이기는 것을 노립니다. 새 상승 흐름이 자주 생기는 종목에 맞습니다. 오르내리기만 하는 종목에서는 꼭대기에서 사는 일이 많습니다.
- 살 때: 돌파 매수, 기준가 `max(H 최근 n일)`, 상한 `×(1+cap%)`. 세기 `C_d/기준가`. 팔 때: `C_d < lowest(m)`(d 제외) → 시장가.
- 값: `n` 20 (10~120), `m` 10 (5~60), `cap_pct` 1.0 (0.05~3).

**`macd_turn` MACD 전환** (추세)
- 설명: 빠른 평균과 느린 평균의 차이가 커지기 시작하는 순간을 찾습니다. 차이가 자기 평균선을 위로 넘으면 사고, 아래로 내려오면 팝니다. 이동평균 추세보다 빨리 사고팝니다. 대신 틀리는 때도 더 많습니다. 긴 평균선 위에서만 사도록 하면 큰 하락장에서 사는 일을 줄일 수 있습니다.
- `M=EMA12−EMA26`, `S=EMA9(M)`. 살 때: `M_{d−1}≤S_{d−1}`, `M_d>S_d`, (`trend>0` 이면) `C_d>SMA(trend)` → 시가 근처 지정가. 팔 때: `M_d<S_d` → 시장가. 세기 `(M−S)/C`.
- 값: `fast` 12 (5~30), `slow` 26 (15~80, fast 보다 큼), `signal` 9 (3~30), `trend` 60 (0 또는 20~250), `chase_pct`.

### 5.3 거르개 (`filters.py`)

`check(x, daily, index_daily, spec, p, day, now) -> tuple[Check, ...]`. 하나라도 실패하면 그 기법의 새 매수를 막는다(`FILTERED`, 자료가 모자라면 `DATA_SHORT`). 이미 걸린 매수 주문도 취소한다. ADX·RSI 는 기법의 시간 단위(판단 봉 또는 일봉)로 계산한다.

| id | 막는 때 | 값 (범위) | 기본 |
|---|---|---|---|
| `adx` 추세 세기 | 되돌림 기법: ADX ≥ `reversal_max`. 추세 기법: ADX < `trend_min` | `period` 14 (2~100), 25 (5~100), 20 (0~60) | 꺼짐 |
| `rsi` 과열·과매도 | 되돌림: RSI > `reversal_max`. 추세: RSI > `trend_max` | `period` 14 (2~100), 35 (1~100), 75 (50~100) | 꺼짐 |
| `market_trend` 시장 방향 | 지수 ETF 종가 ≤ SMA(`n`). US 는 `SPY`/`QQQ`, KR 은 `069500` 중 고름 | `n` 50 (10~200) | 꺼짐 |
| `liquidity` 거래대금 | 20일 평균 거래대금 < `min_value` | US 500만 달러, KR 10억 원 (0~) | 켜짐 |
| `session_edges` 장 시작·끝 | 시작 뒤 `first_min` 분 안, `trade_end_ts` 전 `last_min` 분 안 | 5 (0~180), 15 (0~180) | 켜짐 |

`rsi2_dip` 처럼 RSI 를 스스로 쓰는 기법에는 `rsi` 거르개를 적용하지 않는다(`MethodSpec` 에 `skip_filters=("rsi",)`). 일봉 기법에는 `session_edges` 의 `first_min` 을 적용하지 않는다.

### 5.4 지키기 (`guards.py`)

| id | 규칙 | 값 (범위) | 기본 |
|---|---|---|---|
| `stop_loss` | 손절가 `산 가격×(1−pct%)`. 밤을 넘기는 기법으로 산 종목은 `overnight_pct` 를 쓴다 | `pct` 3 (0.1~20), `overnight_pct` 8 (0.1~40) | 켜짐. **실거래는 끌 수 없음** |
| `take_profit` | 지정가 매도 `산 가격×(1+pct%)` | 5 (0.1~100) | 꺼짐 |
| `trailing` 따라가는 손절 | 최고가가 `산 가격×(1+start%)` 이상이면 손절가 `최고가×(1−trail%)` | 2 (0.1~50), 1.5 (0.1~30) | 꺼짐 |
| `max_hold` | 산 날 포함 `days` 거래일이 지나면 시장가 | 10 (1~250) | 꺼짐 |
| `flatten` 장 마감 전 정리 | `trade_end_ts − now ≤ max(min분, 판단 봉 길이)` 이면 시장가. 봉이 길어도 마지막 판단에서 꼭 정리되게 한다. `scope`: `intraday`(`holds_overnight` 이 아닌 기법으로 산 것만) / `all` | 10 (1~60) | 켜짐, `intraday` |
| `no_rebuy_after_stop` | 손절선(따라가는 손절 포함)에 닿아 판 종목은 그날 다시 사지 않음 | - | 켜짐 |

`flatten` 대상인데 전날 정리하지 못하고 남은 종목(서버가 꺼져 있었던 때)은 다음 거래일 첫 판단에서 바로 판다. 코드에서 없어진 기법으로 산 종목은 밤을 넘기는 기법으로 보아 급히 팔지 않고 넓은 손절로 지킨다.

손절가는 `stop_loss`, `method_stop`, `trailing` 중 **가장 높은 값**(가장 먼저 닿는 값)이다. 지정가 매도 가격은 기법 목표와 `take_profit` 중 **낮은 값**이다(한 종목에 매도 주문은 하나).

## 6. 판단 엔진 (`engine.py`)

```python
def decide(cfg: AccountConfig, view: MarketView, state: AccountState, flags: RunFlags) -> Decision
# RunFlags(buy_paused, config_error, sell_now: 팔기를 누른 종목들). 같은 입력이면 항상 같은 출력. 입력을 바꾸지 않는다.
def size_order(cfg, equity, free_cash, limit_price, invested=0.0) -> tuple[int, str]     # (수량, 사유 코드)
def begin_day(state, view) -> AccountState          # 거래일이 바뀌었을 때만 하루 기준을 새로 잡음. 같은 날엔 그대로
def accept(state, decision) -> AccountState         # 의도를 걸린 주문으로. 주문 이름 = o_<판단 시각>_<종목>_<B|S>
```

`begin_day` 를 먼저 부르지 않아 `state.day` 가 오늘이 아니면 `decide` 는 `ValueError` 를 낸다(기준 금액이 조용히 틀리지 않게). 같은 판단을 다시 처리해도 주문 이름이 같아 장부에 두 번 적히지 않는다.

`decide` 는 "다음 봉이 시작되기 직전"에 부른다. 입력에는 마감된 봉만 있고, 나온 의도는 다음 봉부터 체결된다.

**판단 순서** (바꾸지 않는다. 화면과 판단 원리 페이지도 이 순서로 보여 준다)

1. 장이 닫혀 있으면 의도 없음(`MARKET_CLOSED`). `open_ts ≤ now < trade_end_ts` 만 열린 것으로 본다(국내 종가 단일가 시간은 닫힘).
2. **하루 손실**: `평가액 = 현금 + Σ(수량×최근가)`. `평가액 ≤ day_start_equity×(1−daily_loss_pct%)` 이면 모든 미체결 취소와 보유 전부 시장가(`DAILY_LOSS`). `halt` 는 실거래 `"stop"`(사용자가 다시 켤 때까지), 가상·시험 `"day"`(다음 거래일부터 다시). 이미 `day_halted` 면 새로 사지 않는다.
3. **보유 종목** (종목 목록 순서): 자료가 없으면 기존 손절가만 유지. 순서대로 처음 해당하는 것 하나:
   사용자가 팔기를 누름(`USER_SELL`) → `flatten` → `max_hold` → 손절가 갱신 뒤 `last_price ≤ 손절가` 면 시장가 → 기법 `exit` 가 `market` → 지정가 매도 유지·변경 → `HOLD`.
   목록에서 빠졌지만 보유 중인 종목도 여기서 계속 관리한다.
   시세를 못 믿거나 없으면(`DATA_*`) 기법 `exit` 만 건너뛴다. 시간 규칙과, 현재가가 있으면 손절은 그대로 하고 걸린 매도 주문은 둔다. 기법의 팔 조건이 사라지면 매도 주문을 취소한다. 이미 시장가로 파는 중이면 또 내지 않는다. 남은 매수 주문(부분 체결)은 취소한다.
   `LOCKED` 종목은 손절도 내지 않는다. 확인하지 못한 주문이 매도였다면 사용자의 주식을 팔 수 있기 때문이다. 걸린 매수 주문의 돈과 자리는 계속 차지한 것으로 센다.
4. **보유하지 않은 종목**: `blocked_code` → `BUY_PAUSED`/`CONFIG_INVALID`/`DAY_HALTED` → `REBUY_BLOCKED`(오늘 손절했거나 직접 판 종목. 직접 판 것은 지키기를 꺼도 막는다)를 확인한다. 막혔어도 기법 검사 목록은 계산해 화면에 보여 준다. 켠 기법을 우선순위대로 보고, 거르개를 통과하고 신호가 있는 첫 기법을 후보로 한다. `once_per_day` 인데 `entered_today` 에 있으면 `ONCE_PER_DAY`. `flatten` 대상 기법은 정리가 시작되는 시각(`max(flatten.min, 판단 봉 길이)`)부터 후보에서 뺀다. `last_min` 은 거르개가 따로 막는다. 이유는 살 조건이 됐는데 막힌 기법의 것을 먼저 보여 준다.
5. **이미 걸린 매수 주문**: 같은 기법의 신호가 남아 있으면 자리와 돈을 그대로 가진다. 신호가 없어졌으면 취소한다. 더 센 후보가 나와도 빼앗지 않는다(주문을 자주 바꾸지 않기 위함). 주문이 걸린 종목은 그 주문을 낸 기법만 보며, 취소한 종목은 다음 판단에서 다시 본다.
6. **자리 배정**: `빈자리 = max_positions − 보유 − 남긴 매수 주문`. 새 후보를 `(우선순위, −세기, 목록 순서)` 로 정렬해 앞에서부터 채운다. 못 들어간 후보는 `NO_SLOT` 과 "자리 3개가 모두 찼습니다. 우선순위가 더 높은 AAA 를 골랐습니다" 같은 이유를 남긴다.
7. **수량**: `쓸 돈 = min(평가액×position_pct%, 현금−남긴 매수 주문 금액−평가액×cash_reserve_pct%)`. 실거래는 `max_order_amount` 와 남은 `budget_total` 도 `min` 에 넣는다. `수량 = floor(쓸 돈 / (지정가×(1+미끄러짐)×(1+매수 수수료)))`(가상에서 체결가가 지정가보다 조금 비싸져도 현금이 모자라지 않게). 그날 시가를 아직 모르는 돌파 주문은 지금 가격으로 어림하고, 체결 때 잡아 둔 돈(`budget`) 안으로 수량을 줄인다. 1주가 안 되면 `BELOW_ONE_SHARE` 또는 `NO_CASH`. 가상·실거래·기법 시험 모두 정수 주만 쓴다.
8. **재주문**: 걸린 주문과 새 가격 차이가 `reprice_pct` 미만이거나 마지막 주문 뒤 `reprice_min_sec` 가 안 지났으면 `keep`. 아니면 `replace`. 수량만 달라진 매수는 `keep`. `keep` 일 때 보여 주는 문장은 주문을 낼 때의 문장(`order.reason`)에 그대로 두는 까닭을 붙인 것이다. 지금 값으로 새로 쓰면 걸린 가격과 맞지 않는다.
9. **주문 상한**: 최근 1시간·오늘의 새 주문 수가 상한이면 `place`/`replace` 를 없앤다(`ORDER_LIMIT`). **시장가로 파는 주문(손절·정리)과 취소는 상한에 걸리지 않는다**(시장가 매도는 횟수에 더하고, 취소는 새 주문이 아니라 더하지 않는다). 지정가 매도는 상한에 걸리지만 손절은 계속 지킨다.
10. 종목마다 `SymbolDecision` 하나, 계좌마다 `account_reason` 하나를 만든다.

엔진이 정하는 이유 문장은 `engine.py` 의 `explain()` 한 곳에서 만들고, 기법과 거르개의 자세한 이유는 각자의 `reason`·`note` 를 쓴다. 주문 가격은 단위를 맞춘 뒤 엔진이 붙인다. 예: `"사지 않음: 현재가($101.20)가 VWAP($100.40)보다 낮지 않습니다."`

```json
{"ts": 1766586900, "account_code": "NO_SIGNAL", "account_reason": "2개 종목 중 살 조건이 된 것이 없습니다.", "halt": null,
 "intents": [{"op": "place", "symbol": "AAA", "side": "BUY", "kind": "limit", "qty": 12, "price": 99.40,
   "method_id": "vwap_reversion", "reason_code": "ENTRY", "reason": "VWAP($100.40)보다 1% 낮은 가격에 삽니다. 지정가 $99.40."}],
 "symbols": [{"symbol": "BBB", "status": "waiting", "reason_code": "FILTERED", "chosen_method": null,
   "reason": "추세가 너무 셉니다(ADX 31.2, 기준 25 미만).", "stop_price": null, "target_price": null,
   "checks": {"filter:vwap_reversion:adx": [{"id": "adx_max", "label": "추세 세기", "value": 31.2, "target": 25, "op": "<", "ok": false, "unit": "", "note": "추세가 너무 셉니다(ADX 31.2, 기준 25 미만)."}]}}]}
```

## 7. 체결·비용·장부

### 7.1 체결 규칙 (`fills.py`, 가상과 기법 시험이 공유)

```python
def step_symbol(bar: Bar, pos: Position | None, orders, day_open: float | None, cost: Cost, market: str) -> list[Fill]
                                                       # 손절가는 pos.stop_price, 산 봉에서는 주문의 stop_pct·method_stop
def step_account(state, bars: {종목: Bar}, day: MarketDay, day_opens: {종목: 그날 첫 봉 시가}, cost) -> (AccountState, list[Fill])
def drop_day_orders(state) -> AccountState             # 연속 거래가 끝났을 때. begin_day 도 부른다
```

`backtest/engine.py` 의 보수적 규칙을 그대로 잇는다. 한 봉 안의 순서:

1. 거래량이 0인 봉은 아무것도 체결하지 않는다(국내 1분봉은 거래 없는 분도 봉이 온다).
2. 시장가로 팔기: 시가.
3. 보유 중: 시가가 이미 손절가 이하면 시가, 저가가 닿으면 손절가. 손절이 아니면 매도 지정가: 시가가 이미 이상이면 시가, `고가 ≥ 지정가×(1+buffer%)` 면 지정가. 둘 다 가능하면 손절.
4. 미보유, 지정가 매수: 시가가 이미 이하이면 시가, `저가 ≤ 지정가×(1−buffer%)` 면 지정가.
5. 미보유, 돌파 매수: 기준가 = `trigger` 또는 `day_open+trigger`. `고가 ≥ 기준가` 이고 시가 ≤ 상한이면 `max(시가, 기준가)`. 시가가 상한보다 높으면 `저가 ≤ 상한` 일 때만 상한에 체결.
6. **산 봉에서도 저가가 손절가 이하면 손절**(순서를 모르면 불리한 쪽). 산 봉에서 익절은 인정하지 않는다.
7. 연속 거래가 끝나면(`trade_end_ts`) 걸린 주문은 모두 사라진다. 다음 거래일 첫 판단에서 새로 낸다. 그날 체결되지 못한 시장가 매도만 남아 다음 거래일 첫 봉 시가에 판다.
8. 청산한 봉에서 다시 사지 않는다. 최고가(`high_since_entry`)는 봉 처리 뒤에 갱신해 다음 판단부터 쓴다. 산 봉의 고가는 사기 전에 나온 값일 수 있어 산 가격과 종가 중 높은 값만 친다.

3번과 4번의 "시가가 이미 넘어섰으면 시가"는 버퍼를 보지 않는다(이미 넘어선 주문은 줄을 서지 않으므로). 옛 엔진은 이때도 버퍼를 봐서, 버퍼가 0보다 클 때만 거래가 조금 다르다.

미끄러짐은 모든 체결가에 불리하게 `slippage_side_pct` 만큼 준다. 부분 체결은 흉내 내지 않는다(도움말에 적는다). 판 돈은 다음 판단부터 쓴다.

### 7.2 장부 (`ledger.py`)

한 줄에 사건 하나. `seq` 는 1부터 1씩 는다. 금액은 소수 6자리로 반올림한다.

```json
{"seq":1,"ts":1766570000,"type":"open","cash":10000}
{"seq":2,"ts":1766586960,"type":"buy","symbol":"AAA","qty":12,"price":99.42,"fee":1.19,"tax":0,"method":"vwap_reversion","day":"2025-12-24","reason_code":"ENTRY","reason":"…","ref":"o_…:12","cash_after":8805.77,"method_stop":null}
{"seq":3,"ts":1766590000,"type":"sell","symbol":"AAA","qty":12,"price":100.80,"fee":1.21,"tax":0,"method":"vwap_reversion","day":"2025-12-24","reason_code":"METHOD_EXIT","reason":"…","ref":"o_…:12","pnl":14.16,"cash_after":10014.16}
```

종류: `open`, `deposit`, `withdraw`, `buy`, `sell`, `reset`(여기부터 새로 계산), `split`(액면분할·병합. 3A 가 추가), `adjust`(실거래에서 사용자가 봇 보유분을 직접 판 경우. `qty`·`price`·`day`. 그 가격에 판 것으로 계산해 현금에 더한다. 그러지 않으면 하루 손실로 잘못 센다). `deposit`·`withdraw` 는 `amount`. `pnl` 은 수수료·세금을 뺀 값이다. `day` 는 거래일이며, 산 날과 마지막으로 판 날을 장부만으로 되살리는 데 쓴다. 적힌 `pnl`·`cash_after` 가 다시 계산한 값과 다르면 장부가 깨진 것으로 본다. `reset` 뒤에도 옛 `ref` 는 기억한다. 칸 목록은 `ledger.py` 맨 위에 있다.

```python
def replay(events: Iterable[dict]) -> LedgerState          # 현금·보유·실현손익. 순수 함수
def apply(state: LedgerState, event: dict) -> LedgerState  # 돈이나 수량이 음수가 되면 LedgerError
def stats(events, last=None) -> dict   # 전체·기법별·종목별 {청산 수, 승률, 손익(판 것), 안 판 것의 손익, 비용}. last = 종목별 지금 가격. 승률 = 이익 청산/전체 청산(ADR-0018)
                            # 나눠 팔려도 다 팔렸을 때 한 번으로 센다. adjust 는 손익에만 넣는다
def record(path, state, event, sync=False) -> (LedgerState, 적은 줄 | None)   # 확인 → 파일 → 새 상태. 이미 있는 ref 면 None
def load(path) -> (LedgerState, 사건 목록, 깨진 마지막 줄을 버렸는지)
def fill_event(fill, day) -> dict
```

`ref` 가 같은 사건은 두 번 넣지 않는다(재시작·재시도에도 체결이 두 번 기록되지 않게).

**`split`** (`symbol, price_ratio, qty_ratio, price, day, ref="split:<종목>:<거래일>"`): 가격이 `price_ratio` 배, 수량이 `qty_ratio` 배가 된 것이다. 보유의 `qty×qty_ratio`, `entry_price`·`method_stop`·`high_since_entry`·`last_price`·`stop_price` 와 `last_exit.price` 에 `price_ratio` 를 곱한다. 1주가 안 되는 나머지는 `price`(조정 뒤 가격)에 판 것으로 계산해 현금에 넣고 손익에 더한다(청산 수에는 넣지 않는다). 보유가 없고 `last_exit` 만 있어도 적는다(사팔사팔이 판 가격을 쓰기 때문).

## 8. 토스 연결과 시세

### 8.1 토스 연결 (`toss_client.py`) — ADR-0022

```python
class TossClient:
    def configure(self, client_id, client_secret, account_seq) -> None       # 키가 바뀌면 토큰 폐기
    @property
    def configured(self) -> bool
    def request(self, method, path, *, group: str, priority: int, params=None, body=None,
                account=False, timeout=(5, 10)) -> TossResult
def get_toss_client() -> TossClient                                          # 프로세스에 하나
@dataclass(frozen=True)
class TossResult: outcome: str; status: int; code: str; data: object; message: str
# outcome: "ok" | "rejected"(4xx, 처리되지 않음이 확실) | "unknown"(시간 초과·5xx·깨진 응답) | "unavailable"(토큰·한도로 보내지 못함)
```

- **키 넣기**: 서버가 뜰 때(봇 복구 앞)와 설정 화면에서 토스 키를 저장한 직후, `api/vwap_api.py` 의 함수 하나가 `get_toss_client().configure(...)` 를 부른다. 새 코드(`core/trading/`)는 키를 직접 읽지 않는다. 키가 없으면 `configured` 가 거짓이고 시세는 Yahoo 로만 온다(실거래는 시작할 수 없다).
- **토큰**: `_token_lock` 안에서 한 번만 발급한다. 다른 스레드는 결과를 기다린다. 만료 60초 전에 미리 바꾼다. 401 이고 코드가 `invalid-token`/`expired-token`/`token-revoked` 면 "내가 쓴 토큰이 아직 현재 토큰일 때만" 새로 받고 **1회** 다시 보낸다. 그 밖의 401·403 은 다시 보내지 않는다.
- **토큰 다툼**: 10분 안에 `token-revoked` 가 3번이면 다른 곳에서 같은 키를 쓰는 것이다. 10분 동안 재발급을 멈추고 `TOKEN_CONFLICT` CRITICAL 을 보낸다. 단, 실거래(우선순위 0·1)는 손절이 멈추지 않도록 이때도 1분에 1번까지 재발급한다. PC 개발 환경에서는 S9 와 같은 키로 서버를 켜지 않는다(운영 문서에 적는다).
- **한도**: 그룹별 초당 호출 = 공시 한도의 80%(ORDER 8, ORDER_HISTORY 4, MARKET_DATA 12, MARKET_DATA_CHART 16, ORDER_INFO 4·09:00~09:10 은 2, ASSET 4, STOCK 4, MARKET_INFO 2, ACCOUNT·STOCK_ALL 0.8, CONDITIONAL_ORDER 4). `X-RateLimit-Limit` 이 더 작으면 그 값의 80% 로 낮춘다. 429 면 그룹 전체가 `Retry-After`(없으면 1초부터 두 배씩, 최대 30초)+지터만큼 쉰다.
- **우선순위**: 0 실거래 주문·취소, 1 실거래 시세·체결 확인, 2 가상 시세와 화면 조회, 3 백테스트 내려받기. 기다리는 요청 중 낮은 숫자부터 보내고, 3은 그룹 한도의 절반까지만 쓴다. 기다림 상한: 0·1 은 5초, 2는 20초, 3은 60초. 넘으면 `unavailable`.
- **HTTP**: 스레드마다 `requests.Session` 하나(연결 재사용). 주소는 코드 상수, TLS 검증 켬, redirect 따라가지 않음. 로그에는 그룹·경로·상태 코드·걸린 시간만 남긴다. 토큰·키·계좌 번호·응답 본문은 남기지 않는다.
- **옛 `TossBroker`**: 생성자와 반환값은 그대로 두고, 토큰 발급과 HTTP 전송만 공유 연결에 맡긴다. 생성 위치 3곳(`core/vwap/bot.py`, `api/vwap_api.py` 2곳)의 동작은 같다. 넘어온 키가 공유 연결과 다르면 `configure` 한다. 옛 모의(Mock) 분기 조건(ADR-0010)은 바꾸지 않는다. 우선순위는 REAL 봇 1(주문은 0), 가상 봇·화면 조회·옛 백테스트는 `background_calls()` 로 감싸 2.

### 8.2 시세 (`market_data.py`)

```python
class MarketData:
    def minute_bars(self, market, symbols, since_ts, priority) -> dict[str, Bars]       # 마감된 1분봉
    def decision_bars(self, market, symbol, bar: str, count: int) -> Bars               # 1·5·15분, 정규장만
    def daily_bars(self, market, symbol, days: int) -> Bars                             # 전 거래일까지
    def last_prices(self, symbols, priority) -> dict[str, Quote]                        # 토스만. Quote(price, ts)
    def market_day(self, market, date) -> MarketDay | None                              # None = 휴장
    def fx_daily(self, start, end) -> dict[str, float]                                  # USD/KRW
    def history(self, market, symbol, bar, start, end, progress) -> HistoryRef          # 백테스트용 파일
    def dividends(self, market, symbol, start, end) -> list[tuple[str, float]]
    def search_symbols(self, market, query, limit=20) -> list[dict] | None              # None = 목록을 받지 못함
    def price_adjustment(self, market, symbol, day) -> float | None                     # 그날부터 적용된 분할 비율
```

- **시각 통일**: 토스 1분봉은 끝난 시각이므로 60초를 뺀다. Yahoo 는 그대로 쓴다. 변환은 이 파일 한 곳에서만 한다. 옛 `TossBroker` 의 시각은 바꾸지 않는다(옛 봇 동작 유지).
- **정규장만**: `open_ts ≤ t < close_ts`. 국내 종가 단일가 봉(시작 시각 15:30)은 장중 판단에 쓰지 않는다. 판단 봉은 장 시작을 0분으로 하는 칸에 1분봉을 모은다. 거래가 없어 봉이 빠진 분은 채우지 않는다.
- **마감 판정**: `봉 끝 시각 + 3초 ≤ 지금` 인 봉만 쓴다.
- **튀는 값 다듬기**: 미국 분봉(1분봉과, 백테스트에서 바로 받는 Yahoo 5·15분봉)에는 일반인이 체결할 수 없는 거래의 가격이 섞일 수 있다(토스 안내). 고가·저가가 `시가·종가·직전 종가` 의 범위에서 5% 넘게 벗어나면 그 범위 끝으로 자르고 횟수를 센다. 가짜 체결과 가짜 손절을 막기 위함이며, 앞날의 봉은 쓰지 않는다.
- **한 번만 받기**: (시장, 종목)마다 메모리에 오늘과 지난 거래일의 1분봉을 둔다. 판단 봉은 부를 때마다 합친다(이 PC 실측 1.4ms). 그래서 판단 봉이 다른 계좌끼리도 같은 자료를 쓴다. 판단 봉은 최대 620개까지 준다(기법이 쓰는 최대 600개에 여유를 더한 값). 같은 분의 요청은 하나로 합친다(진행 중인 요청을 기다린다).
- **지난 거래일 분봉**: 거래일마다 정규장 끝 시각을 `before` 로 주면 2쪽으로 하루치가 된다(정규장 밖 봉을 건너뛴다). 받은 하루치 1분봉은 `minute/` 에 저장해 다시 받지 않는다. 오늘 것부터, 그다음 최근 날부터 채운다. 오늘 봉만 쓰는 기법(VWAP 되돌림 등)은 바로 시작하고, 평균선이 긴 기법은 다 채워질 때까지 `DATA_SHORT` 다. 추세 눌림목은 기본값에서도 15분봉이면 7거래일치가 필요하다.
- **출처**: 토스 → 실패하거나 키가 없으면 Yahoo(기존 `bar_source` 의 requests 방식). 한 종목의 분봉은 지난 거래일까지 모두 한 출처로 둔다. 토스 미국 1분봉은 일부 거래소만 세어 거래량 크기가 Yahoo 와 다르므로, 섞으면 평균 거래량과 견주는 기법이 잘못 판단한다. 바뀌면 그 종목의 분봉을 전부 새 출처로 다시 받고, 같은 날 다시 되돌리지 않는다. 오늘 토스 봉을 이미 받고 있던 종목은 **3분 연속** 실패했을 때만 바꾼다(잠깐 끊긴 것으로 하루 종일 바뀌지 않게). 그동안은 받아 둔 봉을 준다. **실거래는 토스만 쓴다**(9.2장).
- **백테스트 분봉**: 최근 60일 안의 5·15분봉과 30일 안의 1분봉은 Yahoo 를 먼저 쓴다. 종목마다 1~5번 호출로 끝난다(토스는 1분봉 200개씩이라 종목마다 100번이 넘는다). 그보다 오래된 기간이나 Yahoo 실패 때만 토스를 쓴다. **일봉은 항상 Yahoo 를 먼저** 쓴다. 한 번 호출로 수십 년이 오고, 토스는 200개씩이라 10년이면 종목마다 13번이다(화면이 기다리는 계산이라 오래 걸리면 안 된다). 분할만 반영된 `close` 를 쓰고 배당까지 반영한 `adjclose` 는 쓰지 않는다. 배당은 따로 계산하므로 두 번 세게 된다. 토스 수정주가는 기준가가 전날 종가와 다르면 까닭을 가리지 않고 반영하므로(미국은 5% 를 넘을 때만. 토스 FAQ) 큰 배당이 섞일 수 있어 뒤로 둔다. 결과에 출처를 적는다.
- **지금 가격 표시**: 토스 현재가. 없으면 마지막 1분봉 종가와 그 시각을 함께 보여 준다.
- **캐시 크기**: `trade_cache` 전체 300MB 상한. 넘으면 오래 쓰지 않은 파일부터 지운다.
- **일봉**: 가격은 수정주가. 그날 처음 필요할 때 받고, 그것이 장이 열리기 전이었으면 장이 열린 뒤 한 번 더 받는다(분할이 밤사이 반영되므로). 겹치는 최근 5일 종가가 저장본과 0.5% 넘게 다르거나 겹치는 날이 없으면 전부 다시 받는다. 오늘 받은 것은 메모리에 두고 파일을 다시 읽지 않는다.
- **저장분의 가격 기준 확인**: 저장해 둔 분봉과 백테스트 시세는 받을 때의 수정주가다. 그 뒤 분할이 있으면 새로 받은 봉과 크기가 달라 폭락이나 폭등으로 보이고, 가지고 있지 않은 관심 종목에서 잘못된 매수가 나온다. 그래서 저장분을 쓰는 `decision_bars` 와 `history` 는 먼저 위 일봉 갱신을 거친다. 일봉이 달라졌거나 견줄 일봉 저장분이 없으면 그 종목의 분봉·백테스트 저장분과 메모리를 모두 버리고 다시 받는다. 일봉을 받지 못해 확인하지 못한 동안에는 지난 날 저장분을 쓰지 않고 오늘 봉만 준다(긴 자료가 필요한 기법만 쉰다). `history` 는 이때 하루치 저장분을 쓰지 않고 새로 받는다. 한 번에 받아 둔 기간 자료가 요청한 기간을 다 담고 있으면 그것을 쓰고, 확인하지 못했다는 안내를 `notes` 에 넣는다(한 파일 안의 가격 기준은 서로 같다). 부르는 쪽은 `notes` 를 화면에 보여 준다.
- **액면분할·병합** `price_adjustment(market, symbol, day) -> float | None`: 직전 거래일 일봉을 `adjusted=true` 와 `false` 로 한 번씩 받아 종가의 비를 낸다(1.0 = 조정 없음). 출처가 Yahoo 면 `events=splits` 의 그날 비율을 쓰고, 분할이 없다는 답(1.0)은 그날의 일봉이 이미 나온 뒤에만 한다(장이 열리기 전에는 분할이 목록에 없을 수 있다). 확인하지 못하면 `None`. 1.0 과 `None` 은 5분만 기억하고 다시 묻는다. 분할 비율은 계속 기억한다. 비가 1에서 1% 넘게 벗어나면 그 종목의 1분봉 저장분을 버리고 다시 받는다(조정 전후 가격이 섞이지 않게).
- **장 운영**: 토스 `/market-calendar/{US|KR}` 를 날짜별로 저장. 앞뒤 영업일도 함께 오므로 그 사이에 낀 평일은 휴장으로 적는다. 이미 아는 날은 잠금 없이 바로 답한다(백테스트 내려받기가 실거래를 막지 않게). 없으면 규칙(평일, US 09:30~16:00 현지, KR 09:00~15:30, 서머타임은 `us_is_dst_on_date`)을 쓰고 `source="rule"` 로 표시한다. 휴장일에는 봉이 안 와서 매매가 없다.
- **환율·배당**: 토스는 환율을 시점 하나씩만 주고 시세에 배당이 없다. Yahoo `KRW=X` 일봉과 `events=div,splits` 를 쓴다. 주말·휴일 환율은 직전 값.
- **종목 검색**: `/stocks/all` 을 시장별 하루 1회 받아 저장. 7일 안에 받은 목록이 있으면 바로 그것으로 답하고 새 목록은 뒤에서 받는다. 실패하면 1분 동안 다시 부르지 않는다. 코드나 이름이 똑같은 것 → 앞부분이 같은 것 → 이름에 들어 있는 것 순이고, 같으면 짧은 이름부터. 목록을 받지 못했으면(키가 없음 등) `None` 이라 "찾는 종목이 없음"과 구분된다. 이때는 코드를 직접 적는다.
- **미국 시세의 범위**: 토스 미국 시세는 일부 거래소의 체결만 담는다. 그래서 VWAP 과 거래량이 다른 차트와 조금 다를 수 있다(도움말에 적는다). 거래대금 거르개는 일봉 거래량으로 계산한다.
- **이용 조건**: 시세는 본인 매매용이며 제3자에게 줄 수 없다. 시세가 들어간 응답은 모두 관리자 전용, 공개 페이지에는 쓰지 않는다. 캐시 폴더는 git·백업에서 제외한다.

## 9. 실행기

### 9.1 가상 (`paper_runner.py`)

모든 가상 계좌를 스레드 하나(`PaperHub`)가 차례로 처리한다. 매분 5초에 깬다.

```
1. 켜진 계좌의 종목을 모은다(중복 제거).
2. 보유·미체결 종목은 매분, 나머지는 판단 봉이 끝난 분에만 1분봉을 받는다(동시 4개).
3. 계좌마다: 새 1분봉을 시간 순서로 fills.step_symbol → 장부 추가 → 상태 갱신.
4. 판단 봉이 끝났거나 장이 막 시작됐으면 decide → 의도를 미체결로 반영 → state.json 저장.
```

- 한 계좌의 예외는 그 계좌만 자동 정지시키고(`auto_stop: CRASH`) 다른 계좌는 계속한다. 허브 스레드가 죽으면 켜진 계좌 모두 자동 정지로 저장하고 알린다.
- **재시작·끊김**: 마지막 처리 뒤 5분 넘게 비었으면 그동안의 봉은 체결·최고가에 쓰지 않는다. 걸려 있던 주문은 `RESTART` 로 취소한다. 보유는 그대로 두고, 지금 가격이 손절가 아래면 다음 봉 시가에 판다. 화면에 "10:20~11:05 는 꺼져 있어 매매하지 않았습니다"를 보여 준다.
- 켜진 계좌는 재시작 뒤 이어서 돈다. `auto_stop` 이 있으면 켜지 않는다.
- **판단을 확정하는 때**: 어느 시각의 판단은 그 시각부터의 봉이 처음 도착했을 때, 그 앞까지 마감된 봉으로 확정한다(ADR-0021 D3). 아직 확정되지 않은 판단은 화면에만 보여 준다. 그사이 끝난 봉에 밀려 쓸 봉이 모자라지 않게 `needed_bars` 보다 10개 더 받는다.
- **끄기**: 걸린 주문을 모두 취소하고 지난 판단을 화면에서 지운다. 보유는 그대로이고 손절도 멈춘다. 다시 켜면 켠 뒤에 시작하는 봉부터 쓴다. 금방 다시 켜도 꺼 둔 동안의 가격으로는 사지도 팔지도 않는다(서버가 5분 안에 다시 켜진 것과 다르다).
- **설정이 틀렸을 때**(파일이 깨졌거나 틀린 값): 걸린 매수 주문을 다음 1분에 바로 취소하고 새로 사지 않는다. 가진 종목이 없어도 걸린 주문이 있으면 취소할 때까지 처리한다. 설정을 고치면 1분 안에 판단을 다시 시작한다.
- **시세 상태**(`blocked_code`): 판단에 쓸 봉이 아직 없으면 `DATA_SHORT`. 마지막으로 거래된 1분봉이 `max(15분, 판단 봉 3개)` 보다 오래됐으면 `DATA_STALE`(시세가 늦거나 거래가 끊긴 종목). 분할을 확인하지 못했으면 `DATA_UNTRUSTED`. 장이 열린 뒤 15분 동안은 오늘 봉이 없어도 `DATA_STALE` 로 보지 않는다. `last_price` 는 마지막으로 마감된 1분봉의 종가다. 가상은 매수 유의(`WARNING_STOCK`)를 보지 않는다.
- **액면분할·병합**: 거래일의 첫 주기(장이 열린 뒤)에 `begin_day` 를 부르기 전에, 가지고 있거나 `last_exit` 가 있는 종목마다 `price_adjustment` 를 본다. 비가 1에서 1% 넘게 벗어나면 `split` 사건(`qty_ratio = 1/price_ratio`)을 적고 사건 목록에 알린다. 분할을 찾지 못했는데(1.0 또는 `None`) 전날 마지막 가격과 오늘 첫 가격이 40% 넘게 다르면 `DATA_UNTRUSTED` 로 두고(현재가도 `None`) 5분마다 다시 확인한다. **가지고 있지 않은 종목도** 이렇게 한다(시세를 주는 곳이 분할을 늦게 반영하는 날 폭락으로 보고 사지 않게). 1.0 이 장이 열린 뒤 10분 동안 이어지면 실제로 그만큼 움직인 것으로 보고 평소대로 돌아간다. 가졌거나 판 적이 있는 종목은 10% 넘게 다를 때부터 답을 받을 때까지 믿지 않는다(3대 2 분할은 33% 차이라 40% 기준에 걸리지 않는다). 1.0 을 받으면 바로 평소대로 돌아간다. 분할을 손실로 잘못 보고 손절하는 일을 막기 위함이다.
- **자산 기록**: 장중 30분마다 한 점, 장 마감 때 한 점. 계좌를 만든 날부터 그래프가 보이게 한다. 한 줄은 `{ts, equity, invested, hold_pct}`.
- **그냥 보유했다면**: 계좌를 처음 켠 때(`reset` 뒤에는 다시) 종목 목록을 같은 금액으로 나눠 샀다고 보고 그때 가격을 `hold.json` 에 적는다. `hold_pct` = 종목마다 `지금 가격/그때 가격 − 1` 의 평균. 비율이라 입출금의 영향을 받지 않는다. 종목 목록을 나중에 바꿔도 처음 기준을 지키고 화면에 "처음 켠 때의 종목 N개 기준"이라고 적는다. 분할이 있으면 그때 가격에도 `price_ratio` 를 곱한다. 실거래도 같은 방법으로 기록한다.
- **성적과 곡선** (`stats`): 성적은 `ledger.stats(사건, 지금 가격)`. 지금 가격은 평가액을 낼 때 쓰는 값과 같아서, 기법별·종목별 `pnl + open_pnl` 의 합이 `평가액 − (시작 금액 + 넣은 돈 − 뺀 돈)` 과 같다. 곡선 `curve` 는 최근 30일은 30분마다, 그 앞은 날마다 마지막 한 점이다. 장부와 곡선 파일은 화면이 열 때만 읽고 메모리에 붙들어 두지 않는다.
- **팔기**: `run.json` 의 `sell_now`(종목 목록)를 `RunFlags.sell_now` 로 넘기고, 보유가 없어지면 목록에서 뺀다. 장이 닫혀 있으면 다음 거래일 첫 판단에서 판다. "모두 팔고 끄기"는 `stop_when_flat=true` + 가진 종목 전부 `sell_now` 이고, 다 팔리면 실행기가 끈다. 그동안은 새로 사지 않으며(판단에는 새로 사기 멈춤으로 넘긴다) 새로 사기를 다시 시작할 수도 없다(`BUSY`). 끄면 그만둔다. 사용자가 따로 누른 `buy_paused` 는 바꾸지 않는다. 판단 봉이 끝나기를 기다리지 않고 다음 1분에 바로 `decide` 를 부른다.

**계좌 작업** (`accounts.py`)

```python
class AccountStore:
    def list(self, include_archived=False) -> list[AccountMeta]
    def create(self, cfg_raw, cash) -> AccountMeta;  copy(aid, name) -> AccountMeta     # 복사는 설정만, 시작 금액은 같게
    def get_config(aid) -> AccountConfig;  save_config(aid, raw, base_rev, actor) -> AccountConfig
    def deposit(aid, amount); withdraw(aid, amount)      # 빼기는 쓰지 않는 현금 안에서만
    def reset(aid, cash); archive(aid, bool); delete(aid)       # 정지 상태에서만
    def run_state(aid) -> RunState;  set_run_state(aid, **changes) -> bool              # 별도 파일, 원자적(ADR-0016)
```

- 상한: 가상 계좌 10개(보관 제외), 동시에 켜기 5개, 보관 20개. 시작 금액 US $100~$1,000,000, KR 10만~10억 원. 입출금도 같은 상한.
- 삭제는 이름을 다시 입력해야 하고 `trash/` 로 옮긴다. 30일이 지났거나 최근 30개에 들지 않는 것은 다음에 지울 때나 서버가 뜰 때 완전히 지운다.
- 설정 저장은 `rev` 가 같을 때만 된다(다른 창에서 먼저 바꿨으면 409). 켜진 채로 바꿔도 되며, 판단 봉이 끝나기를 기다리지 않고 다음 1분에 바로 다시 판단한다(뺀 종목이나 끈 기법의 매수 주문이 몇 분 더 살아 있다가 체결되지 않게). 이름과 알림만 바꾼 것은 다시 판단하지 않는다. 시장은 바꿀 수 없다.
- 잠금 순서: 계좌별 락 → 장부 파일 락. API 와 허브가 같은 계좌별 락을 쓴다. 락을 잡은 채 네트워크를 부르지 않는다.
- 입출금은 하루 손실 기준에도 같은 금액을 더하거나 뺀다(`day_start_equity`). 그러지 않으면 돈을 뺀 것이 손실로 잡혀 모두 팔린다.
- 수익률: 입출금이 있으므로 `평가액 ÷ (시작 금액 + 넣은 돈 − 뺀 돈) − 1`.

### 9.2 실거래 (`live_runner.py`, `live_orders.py`) — ADR-0024

가상과 다른 스레드 하나. 5초마다 돈다.

```
매 5초(정규장)  : ① 미체결 목록 → 체결 반영   ② 현재가 한 번에 조회 → 손절·돌파 감시
판단 봉 마감    : ③ decide → 주문 실행
매 60초         : ④ 보유 수량 대조            장 마감 10분 전·마감 뒤: ⑤ 미체결 정리
```

토스 계좌(미체결·보유)는 장이 열리기 10분 전부터 끝난 뒤 15분까지만 본다. 걸린 주문이 남아 있으면 언제나 본다. 이 시간에 3분 넘게 확인하지 못하면 알리고, 확인될 때까지 새로 사지 않는다.

**단추는 돌던 바퀴에도 바로 적용된다**: 주문을 보내기 직전에 꺼졌는지·멈췄는지를 다시 본다. 토스에 묻는 사이에 누른 끄기·새로 사기 멈춤도 그 뒤의 주문을 막는다. 하루 손실 청산도 그때 켜져 있을 때만 시작한다(껐으면 가진 종목을 그대로 둔다). 단추를 눌러 바퀴가 이어 돌 때는 3초 안의 현재가를 "두 번째"로 세지 않는다.

**시세 신뢰**: 토스 시세만 쓴다. 봉을 못 받으면 새로 사지 않고, 현재가를 받을 수 있으면 손절 감시는 계속한다. 현재가까지 3번 연속 실패하면 CRITICAL, 30분마다 다시 알린다. 손절은 60초 이내 가격이 **2번 연속** 손절가 이하일 때 낸다(잘못 찍힌 가격 한 번에 팔지 않게).
- 손절가 아래의 가격이 왔는데 60초보다 오래된 체결이고 3분 안의 1분봉도 없으면, 받지 못한 것과 같이 세어 알린다(그 가격으로 팔지는 않는다).
- 손절가 위의 오래된 가격만 이어지면 거래가 뜸한 것인지 시세가 멈춘 것인지 알 수 없다. 3분이 지나면 화면에 적고, 10분이 지나면 종목마다 하루 한 번 알린다(`QUIET`).

**지금 손절이 되고 있는지** (`snapshot()["protecting"]`, 화면의 "손절" 한 줄): 하지 못하는 동안에는 된다고 하지 않는다. `on=false` 인 때는 다른 서버가 돌리는 중, 꺼짐, 저장하지 못함, 같은 토스 계좌인지 확인하는 중, 종목별로 시세를 제때 받지 못함·팔리지 않음(이어서 3번 실패, 또는 시장가 매도가 2분 넘게 체결되지 않음)·확인이 필요해 잠김. 장이 닫혀 있거나 국내 종가 단일가 10분 동안은 `on=true` 이고 "지금은 보지 않는다"고 적는다. 보내고 답을 기다리는 주문(`sending`)은 잠김으로 보지 않는다. Discord 알림을 놓쳤어도 볼 수 있게 `warn`·`critical` 사건을 실거래 화면의 "최근 알림"에 보여 준다.

**주문 한 건의 흐름**. `local_id = clientOrderId = "bt-"+hex24`.

```
① orders.jsonl 에 intent(본문 전체, 시각) 기록 + fsync   ← 기록에 실패하면 주문을 보내지 않는다
② POST /orders ─ ok        → ack(orderId)
              ├─ rejected  → done(REJECTED). 같은 판단 봉에서 다시 내지 않는다
              └─ unknown   → 같은 key·같은 본문으로 재요청(최초 전송 뒤 9분까지, 2·4·8…초 간격)
③ OPEN 목록에 없거나 체결 수량이 바뀐 주문만 상세 조회 → progress(누적 체결, 평균가, 수수료, 세금)
④ 누적 체결이 늘어난 만큼만 장부에 추가. ref = "<orderId>:<누적 체결>"
⑤ 끝난 상태(FILLED, CANCELED, REJECTED, REPLACED)면 done. 모르는 상태는 끝나지 않은 것으로 본다
⑥ 미체결 목록에 15초 넘게 없고 끝난 주문 목록(CLOSED)에 있으면, 상태 이름과 상관없이 체결까지 적고 done
```

- ⑥이 필요한 까닭: 일부만 체결된 채 장이 끝난 주문은 `PARTIAL_FILLED` 로 끝난 목록에 남을 수 있다. 끝난 줄 모르면 그 종목의 손절을 낼 수 없다.
- **토스가 봇의 주문을 모른다고 할 때**(2분 넘게 두 목록 어디에도 없음, 내용이 다름): `odd` 로 두고 그 종목을 잠근 뒤 알린다. 사용자가 토스 앱에서 끝난 것을 확인하고 누르면 끝낸다(`settle`). 미체결 목록에 아직 있으면 거절한다.

- **결과를 끝내 모를 때**(9분 지남, 또는 오래 꺼져 있다가 재시작): OPEN·CLOSED 목록에서 종목·방향·수량·가격이 같고 시각이 전송 앞뒤 65초 안이며 봇이 모르는 주문을 찾는다. 두 목록을 60초 간격으로 두 번 성공적으로 읽었는데 없으면 접수되지 않은 것으로 끝낸다. 있으면 **봇이 정하지 않는다**: 그 종목을 잠그고(`LOCKED`) 화면에서 "봇이 낸 주문이 맞나요?"를 묻는다. 목록에는 `clientOrderId` 가 없어 사용자가 낸 주문과 확실히 구분할 수 없기 때문이다.
- 재요청으로 뒤늦게 접수된 매수는 바로 취소 대상이 된다. 옛 봇의 "체결된 것으로 가정"(`assumed`)은 없앤다.
- **취소**: 취소 응답의 번호는 새 번호다. 원래 `orderId` 로 끝난 상태를 확인할 때까지(최대 10초) 새 주문을 내지 않는다. 확인 못 하면 다음 주기로 미룬다. 정정 API 는 쓰지 않는다(미국은 수량을 못 바꿈). 취소 중 체결된 수량은 ④로 들어온다.
- **팔기 전에** 같은 종목의 봇 매수 주문을 취소하고 확인한다. `opposite-pending-order-exists` 면 사용자의 주문이 있는 것이다. 건드리지 않고 잠근 뒤 CRITICAL("앱에서 낸 매수 주문 때문에 손절할 수 없습니다").
- **매도 수량** = `min(장부 수량, sellable-quantity)`. 시장가 매도가 거부되면 5초 간격으로 3번, 그 뒤 1분마다 다시 내고 CRITICAL. 횟수는 체결될 때까지 센다(접수된 뒤 거래소가 거부하는 경우도 있음).
- **큰 금액의 매도는 나눠 낸다**: 토스는 1억 원 이상 주문에 확인 값을 요구하는데 봇은 그 값을 보내지 않는다. 시장가는 5천만 원·3만 달러, 지정가는 9천만 원·5만 달러씩(`sell_piece`). 1회 최대 금액은 매수에만 적용한다.
- **이어지는 거절**: 한 종목의 매수가 3번 이어서 거절되면 30분 쉰다. 접수된 뒤 거부된 주문은 알린다.
- **돌파 매수**: 현재가가 두 번 이어서 기준가 이상이고 상한 이하이면 상한 지정가를 낸다. 토스에 미리 걸지 않는다.
- **정규장 끝**: 미국 `DAY` 주문은 애프터마켓까지 살아 있다. 매수는 마감 전, 매도는 마감 시각에 직접 취소하고 확인한다. 정규장 밖에는 주문을 남기지 않는다. 마감 15분이 지나 하루를 마친 뒤에도, 그 뒤에 서버가 다시 떠도, 끝난 것을 볼 때까지 취소를 다시 보낸다.
- **가격 단위**: `decide` 가 이미 맞춰서 준다(2장). 400 이 올바른 단위를 알려 주면 그 단위로 한 번만 다시 낸다. `confirmHighValueOrder` 는 절대 보내지 않는다(1억 원 이상 주문 불가).

**봇의 돈**: 토스 계좌 잔고가 아니라 장부로 센다. `budget_total` 이 첫 `open` 금액이고, 총액을 바꾸면 차이만큼 `deposit`/`withdraw` 를 넣는다. 평가액과 하루 손실은 이 돈 안에서만 계산하므로 계좌의 다른 돈 때문에 손실이 작아 보이지 않는다. 매수 직전에 `buying-power` 를 보고 둘 중 작은 돈만 쓴다.

**봇 수량과 사용자 수량**: 봇 수량은 장부만 믿는다. 계좌 보유가 봇 수량보다 많으면 나머지는 사용자 것이다.
- 사용자가 이미 가진 종목은 새로 사지 않는다(`USER_HOLDING`). `allow_shared_symbols` 를 비밀번호로 켜면 살 수 있다.
- 계좌 보유가 봇 수량보다 적은 것이 60초 간격으로 2번 확인되면 사용자가 판 것이다. 장부에 `adjust` 를 넣어 봇 수량을 줄이고 알린다. 봇의 주문이 걸려 있으면 그 주문이 방금 체결된 것일 수 있어 10분 동안 본 뒤, 그 주문을 취소해 끝난 것을 확인하고 고친다(줄어든 기록보다 많이 파는 주문이 남지 않게). 걸린 주문의 체결 수량을 그 바퀴에 확인하지 못했으면 고치지 않는다. 고치는 수량은 **처음 본 차이**다(그 뒤에 체결된 봇의 매도나, 사용자가 직접 다시 산 것을 섞지 않게). 봇의 주문이 체결되면 처음부터 다시 본다.
- 팔려는데 팔 수 있는 수량이 모자라면 60초를 기다리지 않고 바퀴마다 계좌를 보아, 두 번 이어서 모자라면 고친다. 급락 때 사용자가 먼저 팔고 바로 다시 산 주식을 봇이 팔지 않게 하기 위함이다. 그래도 10초쯤(토스의 보유 조회가 늦으면 그만큼 더)의 틈은 남는다. 화면과 설명서에 "앱에서 파셨으면 알림이 온 뒤에 다시 사세요"라고 적는다.
- 사용자가 직접 판 종목은 화면의 '팔기'와 같이 그날은 봇이 다시 사지 않는다(`adjust` 의 `reason_code=USER_SELL`).
- **봇에서 빼기**(`take_over`): 봇이 산 종목을 사용자가 직접 관리하겠다고 할 때 쓴다. 걸린 주문을 취소해 끝난 것을 확인하고, 지금 가격에 판 것으로 장부에 적는다. 토스의 주식은 그대로다. 그 뒤로 봇은 그 주식을 팔지도, 손절하지도, 그날 다시 사지도 않는다. 봇이 쓸 수 있는 총액은 줄지 않으므로 계좌의 다른 돈으로 새로 살 수 있다는 것을 확인 창에서 알린다.
- 꺼져 있는 동안 사용자가 팔고 다시 산 종목은 봇이 구분하지 못한다. 켜기 전 점검이 봇의 기록에 남은 종목을 보여 주고, 그런 종목은 먼저 빼라고 알린다.
- 산 뒤 계좌에서 온전한 수량을 한 번도 보지 못했으면(`memo.full`, 이번에 산 때와 함께 적음) 조회가 늦는 것일 수 있다. 판 지 10분이 안 돼 다시 산 종목은 팔기 전의 보유가 늦게 보이는 것일 수 있어 "보았다"고 적지 않는다. 10분을 기다리고, 그래도 적으면 고치지 않고 잠근 뒤(`MISMATCH`) 묻는다. 분할·병합 때문일 수 있을 때도 같다. 사용자가 확인하고 누르면 계좌 수량에 맞춘다(`match_holdings`).

**어느 토스 계좌인지** (`_same_account`, `RealStore.owner`, `owner.json`): 토스 키나 계좌 순번이 바뀐 뒤에만 `GET /accounts` 로 계좌 번호를 읽어, 적어 둔 표시와 견준다. 바퀴에서 토스 계좌를 처음 보기 전에 확인하고, 계좌 조회·주문·취소는 확인한 키로만 나간다(`BoundClient`, `request(only=…)`).
- 같으면 새 키의 표시를 적고 이어서 한다. 답을 받지 못한 주문은 새 키로 다시 보내지 않는다(의도에 어느 키로 보냈는지를 함께 적음, `LiveOrder.keys`).
- 확인하지 못했으면 그 계좌를 보지도 주문하지도 않는다. 화면은 "손절 안 됨"이고, 장 시간에 60초가 넘으면 알린다.
- 다른 계좌면 자동 정지(`OTHER_ACCOUNT`). 장부는 고치지 않는다. 봇이 산 종목이나 끝나지 않은 주문이 남아 있으면 점검이 막는다. 비어 있으면 새 계좌로 시작할 수 있다. 점검하는 사이에 키가 바뀌면 비어 있어도 켜지 않는다(점검한 계좌와 켜는 계좌가 같아야 한다).
- 적어 둔 것이 없거나 깨졌으면 마지막 주문을 보낸 키(`orders.jsonl` 의 `keys`)와 견준다. 봇이 산 종목은 모두 그 주문을 보낸 계좌에 있으므로, 같으면 표시를 다시 적고 이어서 한다.
- 그것도 다르거나 주문한 적이 없으면(`LOST`) 짐작하지 않고 멈춘다(`ACCOUNT_UNKNOWN`). 봇이 산 종목이나 끝나지 않은 주문이 남아 있으면 점검도 막는다. 비어 있으면(처음 켤 때도 같음) 사용자가 점검한 뒤 켤 때 지금 계좌의 것으로 적고, 적지 못하면 켜지 않는다. 이미 확인하고 도는 중이면 파일이 없어져도 손절을 계속한다.
- 계좌 번호는 파일·로그·문장에 넣지 않는다.
- 토스 계좌를 보고 기록을 고치는 단추(계좌에 맞추기, 정리, 걸린 주문을 취소해야 하는 빼기)도 먼저 확인한다.

**액면분할·병합**: 9.1장과 같되 수량은 계좌 보유로 확인한다. `장부 수량/price_ratio` 와 계좌 보유가 1주 안에서 맞으면 그 비로, 장부 수량 그대로면 `qty_ratio=1`(특별 배당 등 가격만 조정)로 `split` 을 적는다. 둘 다 아니거나 `price_adjustment` 가 `None` 이면 그 종목을 잠그고 CRITICAL.

**하루 손실로 파는 중에 서버가 다시 켜지면** 이어서 팔지 않고 꺼진 채로 남기며 알린다(스스로 다시 켜지 않는다는 규칙이 먼저다). **다시 켤 때와 5분 넘게 끊긴 뒤에는** 전에 정한 매도를 버리고 지금 가격으로 다시 판단한다. 하루 손실로 멈춘 날 다시 켜면 그 시점의 평가액부터 하루 손실을 새로 센다. 파는 중에 "봇 끄기"를 눌러 멈춘 기록이 지워졌어도 같다(그러지 않으면 켜자마자 모두 판다).

**켜는 순서**: 점검 → 다른 봇 확인 → 스레드 → 켜짐 저장. 스레드를 저장보다 먼저 켠다. 거꾸로 하면 그 사이에 화면이 읽고 "켜짐인데 스레드가 없다"며 자동 정지로 저장한다. 점검이 도는 몇 초 사이에 끄기를 눌렀으면 켜지 않는다(`STOPPED`).

**저장 공간이 모자라면** 새로 사지 않고 계속 다시 적어 본다. 의도를 적지 못하면 손절 주문도 나가지 않으므로 바로 알린다.

**서버가 둘 떠 있으면**(`live.lock`) 나중에 뜬 쪽은 실거래에 관한 어떤 일도 하지 않는다. 읽어 둔 장부가 낡으므로, 하나만 남긴 뒤 서버를 다시 켜야 쓸 수 있다.

**멈추기 3가지**: ① 새로 사기만 멈추기(매수 주문 취소, 손절·매도는 계속) ② 봇 끄기(봇 미체결 모두 취소, 보유는 그대로, **손절도 멈춤**을 화면에 크게 표시) ③ 모두 팔고 끄기(확인 창 1번. 9.1장의 `sell_now` 방식). 한 종목만 팔기도 같은 방식이다. 모두 비밀번호가 필요 없다.

**비밀번호가 필요한 것** (`risk_increases` 와 시작): 시작, 자동 정지 해제, 기법 켜기, 종목 추가, `budget_total`·`max_order_amount`·`max_positions`·`position_pct`·`daily_loss_pct`·주문 상한 올리기, 예비 현금 줄이기, 주문 가격을 바꾸는 간격과 차이 줄이기, 수수료·세금·체결 오차 낮추기, 손절 % 넓히기, 거르개·지키기 끄기, `allow_shared_symbols` 켜기, 비상 손절 끄기, 기법 값 바꾸기(위험 방향을 자동으로 알 수 없으므로 모두. 꺼 둔 기법의 값도 산 종목을 팔 때 쓰므로 넣는다). 같은 까닭으로 켜 둔 거르개·지키기의 값 바꾸기(손절 좁히기 제외. 값을 0으로 두면 끈 것과 같다), 비상 손절 간격 넓히기, 판단 봉 바꾸기도 넣는다.

**시작 전 점검** (`live_preflight.py`, 조회만): 항목마다 `{"id","label","level":"ok|warn|block","text"}`.

| 항목 | 막음(block) | 주의(warn) |
|---|---|---|
| 토큰·계좌 | 토큰 실패, 계좌 조회 실패 | 토큰 다툼 기록 |
| 설정 | 범위 오류, 손절 꺼짐, 총액·1회 금액 미입력 | `position_pct×max_positions` 가 100% 초과 |
| 옛 봇·다른 실행 | 옛 실거래 봇이 켜짐, 다른 프로세스가 잠금을 가짐 | - |
| 매수 가능액 | 0 | 봇에 남은 예산보다 작음(자동 환전 없음) |
| 장 운영 | 조회 실패 | 지금 휴장·장 마감 |
| 수수료 | - | 조회값이 설정과 다름 |
| 종목 | 정리매매, 거래정지, 상장폐지 | 투자경고·위험, 과열, 레버리지 ETF |
| 보유 충돌 | - | 사용자가 이미 가진 종목(사지 않음), 봇의 기록에 남아 이어서 관리할 종목(`kept`), 기록보다 계좌에 적은 종목 |
| 켜면 바로 파는 종목 | - | 지금 가격이 손절가 아래, 오늘 손실이 이미 하루 한도를 넘음, 지금 가격을 모름(`sell_now`. 시작 창에도 적는다) |
| 남은 주문 | 확인 못 한 주문, 우리 조건주문이 보유 없이 남음 | 사용자의 미체결 |

매수 유의는 종목마다 하루 한 번 다시 보고 `block` 이면 `WARNING_STOCK` 으로 막는다.

**비상 손절** (S9 가 꺼져도 작동, 기본 꺼짐, 마지막 묶음): 토스 조건주문 `SINGLE` 시장가 매도. 발동가 = `손절가×(1−gap_pct%)`(0.5~5, 기본 1), 수량 = 봇 수량. 나중에 사용자의 주식을 파는 일을 막는 규칙:
1. 등록 전에 `emergency.jsonl` 에 의도 기록, 등록 뒤 번호 저장. 우리 번호만 취소한다.
2. 만료일은 **다음 거래일**. 매일 장 시작 뒤 새로 등록하고 옛것을 취소한다. S9 가 오래 꺼져도 하루 이틀이면 사라진다.
3. 봇이 팔기 전에 취소하고 확인한다. 취소가 안 되고 `ORDERING`/`ORDERED`/`COMPLETED` 면 `triggeredOrderId` 를 봇의 매도로 추적하고 따로 팔지 않는다.
4. 봇 수량이 0이 되거나 줄면 바로 취소·재등록. 확인될 때까지 1분마다 다시 하고, 5분 넘게 안 되면 CRITICAL.
5. 사용자와 함께 가진 종목(`allow_shared_symbols`)에는 등록하지 않는다.
6. 시작·재시작·끄기 때 조건주문 목록과 대조한다. 사용자가 봇을 끄면 모두 취소한다. 오류로 자동 정지(`CRASH`)한 때는 보유를 지키도록 남기고, 만료일로 사라지게 한다.
화면 안내: 미국은 정규장 밖에서도 발동하며, 거래가 적은 시간의 시장가 매도는 예상보다 훨씬 싸게 팔릴 수 있다.

### 9.3 옛 보호 규칙 대응표

| 옛 규칙 | 새 엔진 | 이유 |
|---|---|---|
| 0008 세션을 자정으로 끊지 않음, 서머타임 자동 | **유지**(방법 바뀜) | 거래일·정규장 시각으로 센다. 리셋 시각 설정은 필요 없어짐 |
| 0008 세션 시작부터 봉 확보 | **유지** | 장 시작 봉이 없으면 VWAP 기법은 `DATA_SHORT` |
| 0009 시작 대기 중 손절·매도는 허용 | **유지** | 거르개는 매수만 막는다 |
| 0010 못 믿을 봉이면 판단 보류, 3번 연속 CRITICAL | **바뀜** | 토스만 믿음. 현재가가 정상이면 손절은 계속. 모의 봉 자체가 새 코드에 없음 |
| 0016 자동 정지를 청산보다 먼저 저장, 재시작해도 안 켜짐 | **유지** | `run.json` 전용 함수. 저장에 실패해도 멈추고 CRITICAL |
| 0016 실행 상태만 따로 원자 저장 | **유지** | 설정과 파일을 나눠 서로 덮지 못함 |
| 0017 스레드가 죽으면 자동 정지, 자동 청산·재기동 없음 | **유지** | `status.py` 가 스레드 생존도 확인 |
| 0018 저장·시작·실행에서 같은 범위 검사 | **유지** | `validate_config` 하나 |
| 0018 설정이 틀리면 매수만 막고 마지막 정상 값으로 보호 | **유지** | `flags.config_error`. 정상 값이 없으면 산 가격 기준 3% 손절만 |
| 0018 승률은 청산 기준 | **유지** | `ledger.stats` |
| 손실 기준 자산이 재시작 때 새로 잡힘 | **바뀜** | `day_start_equity` 를 거래일과 함께 저장해 재시작해도 이어짐 |
| 체결 조회 불가 시 가정 기록 | **없앰** | 확인될 때까지 잠금 |
| 계좌 전체 보유를 봇 보유로 봄 | **없앰** | 봇 장부 수량만 |
| 0006 D4 실거래 재개 최소 요건 | **바뀜** | 막지 않고, 요건을 못 채웠다는 사실을 시작 창에 표시(결정은 사용자) |

### 9.4 옛 봇과의 관계 — ADR-0021

- **상호 배제** (`live_lease.py`): `acquire("legacy"|"new") -> (bool, 이유)`. 같은 프로세스 락 안에서 양쪽의 저장된 가동 표시와 스레드를 본다. 하나라도 켜져 있으면 다른 쪽은 시작하지 못한다. 시작·재시작 복구가 모두 이 함수를 거친다. 둘 다 켜진 것으로 저장돼 있으면 **둘 다 켜지 않고** CRITICAL. 프로세스가 둘인 경우는 `live.lock` 파일 잠금(`fcntl`, 없는 환경은 생략)으로 막는다.
- **이관** (`legacy_import.build_real_config(old: dict) -> (config, notes)`): 실제 계좌가 없을 때 한 번만. 옛 파일은 읽기만 한다. 종목 → 목록 1개, N·M·띠·σ → `vwap_reversion`, X → `stop_loss` 의 `pct` 와 `overnight_pct` 둘 다, K → `position_pct`, 기준 자본금 → `budget_total`, 손실한도 → `daily_loss_pct`, 간격 → `bar`, 거래 시작 시각 → `session_edges.first_min`, ADX·RSI → 거르개. `max_positions=1`, `flatten` 꺼짐(옛 봇은 밤을 넘김), `running=false`. 새로 켜진 보호(본전 익절, 손절 후 재매수 금지, 재주문 문턱)는 `notes` 로 화면에 알린다. 옛 봇이 가진 주식은 사용자 보유로 본다.
- **떼어 낸 것(5단계)**: 옛 대시보드 화면, 옛 API(`status`, `control`, `logs`, `events`, `backtest`, `replay`, `shadow`, `reset-trades`), 옛 봇 인스턴스·섀도우·재시작 복구·리플레이 정리. `/vwap/legacy` 는 로그인 확인 뒤 `/vwap/real` 로 보낸다. 서버는 옛 봇 모듈을 불러오지 않는다. 옛 실거래는 다시 켤 수 없다.
- **옛 켜짐 표시 정리** (`vwap_api.retire_old_bots`): `start_accounts()` 가 `start_all()` 보다 먼저 부른다. 저장된 설정에 켜짐으로 남은 옛 봇은 꺼짐으로 바꾸고 `MOVED` 까닭을 남긴다(이미 자동 정지 기록이 있으면 그 까닭을 둔다). 실거래는 Discord 와 사건 기록으로 알린다. 실거래는 `live_lease` 를 거치므로 옛·새가 둘 다 켜짐이면 새 쪽도 켜지 않고, 다른 프로세스가 돌리고 있으면 파일을 고치지 않는다. 모듈을 불러오는 것만으로는 설정 파일이 바뀌지 않는다.
- **나중에 지울 파일**: 새 실거래가 **20거래일** 동안 결함으로 인한 CRITICAL 없이 돈 뒤 별도 작업으로 지운다. `core/vwap/` 의 `bot.py`, `broker.py`, `strategy.py`, `shadow.py`, `replay.py`, `replay_job.py`, `replay_engine_adapter.py`, `backtester.py`, `bar_source.py`, `bars_store.py`, `trade_metrics.py`, `strategies/` 와 `backtest/`. 지울 때 이것들을 직접 부르는 시험(`test_vwap_*`, 새 엔진이 옛 판단·체결과 같은지 비교하는 `test_trading_engine`·`test_trading_methods`·`test_trading_fills`)도 함께 손본다.
- **남는 것**: `core/vwap/` 의 `crypto`, `login_sessions`, `config_manager`(로그인·토스 키·옛 거래 기록 읽기), `config_guard`(값 검사 `find_problems`·`check_value` 는 옛 봇만 쓰므로 함께 지운다), `events`(Discord 알림), `session`. S9 의 옛 데이터 파일은 지우지 않고, 실거래 화면에 옛 거래 기록을 읽기 전용으로 보여 준다.

## 10. 백테스트 (`lab/`) — ADR-0025

공통: 비용을 항상 빼고, 항상 "그냥 보유"와 비교한다. 결과 맨 위에 쉬운 한 문장을 둔다. 자산 곡선은 최대 1,000점, 거래는 최대 2,000건까지 보내고 잘렸으면 알린다.

### 10.1 정기 매수 (`dca.py`)

```python
@dataclass(frozen=True)
class DcaPlan:
    items: tuple[tuple[str, str, float], ...]   # (시장, 종목, 비율%). 1~10개, 합 100
    start: str; end: str; currency: str         # "KRW" | "USD". 국내 종목이 있으면 KRW 만
    amount: float; schedule: str                # "daily" | "weekly" | "monthly"
    weekday: int | None; monthday: int | None   # 0~4 / 1~31(없는 날은 말일)
    fractional: bool; reinvest_dividends: bool
    fee_buy_pct: float | None; fee_sell_pct: float | None       # None = 그 종목 시장의 기본값(팔 때는 세금 포함)
    fx_fee_pct: float; dividend_tax_pct: dict[str, float]
def run_dca(plan: DcaPlan, prices: dict[str, Bars], fx: dict[str, float], dividends: dict) -> dict
```

- 매수일이 휴장이면 다음 거래일. 여러 시장이면 종목마다 자기 거래일에 산다. 그날 **종가**에 산다. 정수 주만 살 때 남은 돈은 그 종목 몫으로 다음 회차에 넘긴다. 남은 돈은 기준 통화로 둔다(원화면 산 만큼만 환전한 것으로 본다).
- 원화 기준이면 `원화 금액 ÷ (그날 환율×(1+fx_fee_pct%))` 만큼 달러로 산다. 평가는 그날 환율. 결과에 "주가로 번 돈"과 "환율로 번 돈"을 나눠 보여 준다.
- 배당은 배당락일 보유 수량 × 배당 × (1−세율). 재투자면 그날 종가에 사고(살 때 수수료를 낸다), 아니면 현금으로 쌓는다. 세율 기본 US 15%, KR 15.4%(바꿀 수 있음). 배당 자료를 받지 못했으면 `None`(결과에 안내), 배당이 없으면 빈 목록으로 넘긴다.
- 연환산은 XIRR(날짜/365, −99.99%~1000% 이분법). 기간 90일 미만이면 "기간이 짧아 보여 주지 않음".
- 최대 하락은 넣은 돈의 영향을 뺀 값으로 계산한다: `r_d = (V_d − 그날 넣은 돈)/V_{d−1}` 을 이어 만든 지수의 고점 대비 하락.
- 비교: 같은 총액을 기간의 첫 거래일(종목마다)에 한꺼번에 샀다면. "처음부터 그 돈이 다 있었어야 가능"을 함께 적는다. 한꺼번에 산 쪽의 최대 하락과 `curve` 는 한꺼번에 산 날부터이고, 첫 정기 매수 전의 점은 `invested`·`value` 가 0이다.
- 결과: `invested, value, profit, return_pct, xirr_pct, max_drawdown_pct, dividends, fees, items[{symbol, qty, avg_price, value, …}], buys[], curve[{d, invested, value, lump_sum}], lump_sum{…}`.
- 상한: 30년, 매수 8,000회. 요청 안에서 바로 계산(목표 S9 3초).

### 10.2 사팔사팔 (`swing.py`)

```python
@dataclass(frozen=True)
class SwingPlan:
    market: str; symbol: str; start: str; end: str; bar: str      # "1d"(20년) | "5m"(60거래일)
    entry_price: float | None                                     # None = 그날 종가
    amount: float | None; qty: float | None; fractional: bool     # amount 와 qty 중 하나
    sell_up_pct: float; sell_ratio_pct: float                     # 0.5~100 / 10~100
    buy_down_pct: float                                           # 0.5~50, 판 가격 기준
    runaway: str; runaway_value: float                            # "wait" | "days"(1~250) | "above_pct"(1~100)
    stop_loss_pct: float | None; after_stop: str                  # "end" | "rebuy"
    cost: Cost; reinvest_dividends: bool
def run_swing(plan, bars, dividends) -> dict
def run_grid(plan, bars, dividends, ups: list[float], downs: list[float]) -> dict      # 각각 최대 7개
def run_manual(plan: ManualPlan, bars, dividends) -> dict     # [{date, side, price|null, ratio_pct}] 최대 200개
```

- 상태는 둘이다. **보유**: 목표가(산 가격×(1+A%))에 닿으면 `sell_ratio_pct` 만큼 판다. **대기**: 판 가격×(1−B%)에 닿으면 판 돈 전부로 다시 산다. 일부만 판 경우 다시 살 때까지 더 팔지 않는다.
- 다시 산 뒤 "산 가격"은 다시 산 가격이다. 손절은 평균 단가 기준이다.
- 못 사고 오를 때: 계속 기다리기 / N일 지나면 그날 종가에 다시 사기 / 판 가격보다 U% 오르면 포기하고 그 가격에 다시 사기.
- **하루 안 순서를 모르는 문제**: 한 봉에 행동 하나. 목표와 손절이 함께 닿으면 손절. 산 봉에서 목표가에 팔지 않고, 판 봉에서 다시 사지 않는다. 산 봉의 손절은 본다(그날 종가에 산 봉만 예외다. 그 봉의 저가는 사기 전 일이다). 손절한 날에는 다시 사지 않는다. 갭이면 시가(7.1장과 같은 규칙).
- 직접 넣은 가격이 그날 저가~고가 밖이면 거부하고 가능한 범위를 알려 준다.
- 정수 주만 사고팔 때 팔 몫이 1주보다 적으면 1주를 판다.
- 배당 재투자는 주식을 가지고 있을 때만 그날 종가에 한다. 모두 팔고 기다리는 동안 남은 배당은 다시 산 날 종가에 산다.
- 직접 찍기의 회차는 먼저 판 것부터 실제로 다시 산 수량만큼 짝짓는다. 남은 돈을 모두 써서 샀으면 남은 것도 끝난 것으로 본다.
- 그냥 보유: 같은 수량을 처음에 사서 끝까지 보유(배당 포함, 끝에 파는 비용은 양쪽 모두 빼지 않되 "지금 판다면" 값을 따로 표시).
- 회차 표: `판 날·가격, 다시 산 날·가격, 쉰 날 수, 이 회차 이익(수량×(판 가격−다시 산 가격)−비용), 결과("보유보다 +12.30" / "보유보다 −8.10")`. 다시 못 산 회차는 끝 가격으로 계산해 "아직 못 삼" 표시.
- 결과: `final_value, hold_value, diff, cycles[], fees, idle_days, idle_pct, missed_rise`(쉬는 동안 놓친 오름. 오른 회차만 더함), `avoided_fall`(쉬는 동안 피한 내림. 내린 회차만 더함), `curve[]`. 화면은 둘을 함께 보여 준다.
- 간격표: A×B 칸마다 최종 차이. **앞 절반에서 제일 좋았던 칸이 뒤 절반에서 몇 등이었는지**를 함께 계산해 보여 준다. 문구: "표에서 제일 좋은 칸은 지난 가격에 맞춘 값입니다. 앞으로도 좋다는 뜻이 아닙니다." 상한: 봉 수×칸 수 ≤ 300,000.

### 10.3 기법 시험 (`method_test.py`, `job.py`, `worker.py`)

```python
def run_method_test(cfg: AccountConfig, cash: float, data: TestData, progress) -> dict     # 순수 계산
```

- 봉 `i` 마다: `decide(마감 봉 i−1 까지)` → 모든 종목 `step_symbol(봉 i)` → 장부. 켠 기법이 모두 일봉 기법이고 `flatten` 이 `all` 이 아니면 하루 한 번 일봉으로 돌고, 아니면 `cfg.bar` 로 돈다. 처음 준비 봉 동안은 사지 않는다.
- 하루 손실 한도에 걸리면 그날만 쉰다(가상과 같음). 횟수를 결과에 적는다.
- 하루 끝 값은 그날의 마지막 봉까지 본다. 국내 종가 단일가 봉에서는 매매하지 않지만 평가에는 넣는다.
- 시세가 끊긴 종목은 가상 실행기와 같은 기준으로 `DATA_STALE`. 최대 하락은 판단 봉마다 잰다. 마지막 날은 이미 끝난 날까지만 고를 수 있다.
- 결과: `summary`(최종 금액, 수익률, 최대 하락, 청산 수, 승률, 비용, 그냥 보유 수익률), `curve[{t, equity, hold}]`, `by_method`, `by_symbol`, `trades[]`(산 까닭 `buy_reason` 과 판 까닭 `reason`, 최근 500줄), `skipped`(사유 코드별 횟수. 걸어 둔 매수 주문을 기다린 판단은 `ORDER_OPEN`), `days_halted`, `data`(출처, 빠진 날). 그냥 보유 = 첫날 시가에 종목 목록을 같은 금액으로 나눠 사기(소수점 허용, 살 때 비용은 뺌).
- `by_method`·`by_symbol` 의 `pnl` 은 판 것만, `open_pnl` 은 아직 안 판 것의 평가손익이다. 화면은 둘을 더해 보여 준다(더하면 전체 손익과 같다). 판 것만 보여 주면 물려 있는 종목이 빠져 실제보다 좋아 보인다. 계좌 성적도 같은 규칙이다.
- 청산이 30건보다 적으면 "횟수가 적어 우연일 수 있음"을 표시한다.
- **상한**: 종목 20개, 종목×봉 ≤ 60,000(예: 10종목×5분봉×60거래일 ≈ 47,000, 20종목×일봉×10년 ≈ 50,000, 1분봉은 약 150 종목·일). 넘으면 422 와 함께 "시작일부터 마지막 날까지를 N일 이하로 줄여 주세요"(달력 날수).
- **실행**: 부모가 우선순위 3으로 시세를 받아 `data/trade_cache/jobs/<job_id>/`(`input.json`, `bars/<n>.npz`)에 둔다. 자식은 `[sys.executable, "-I", "-X", "utf8", <worker.py 절대경로>, <job 폴더>]`, `shell=False`, `cwd=<job 폴더>`, `os.nice(10)`. `-I` 라서 환경변수와 현재 폴더의 코드가 섞이지 않고, 저장소 위치는 `worker.py` 가 자기 경로로 찾아 넣는다. 환경변수는 `PATH, HOME, TMPDIR, LANG, LD_LIBRARY_PATH, LD_PRELOAD, SYSTEMROOT, PYTHONUTF8` 중 있는 것만 **허용 목록**으로 넘긴다. 자식은 폴더 안 파일만 읽고 `progress.json`, `out.json` 만 쓴다. `np.load(allow_pickle=False)`.
- 동시 1개, 내려받기 10분·계산 300초 제한, 넘으면 kill. 취소 버튼. 서버가 다시 켜지면 남은 작업은 실패로 표시한다. job 폴더는 최근 5개만 둔다.
- 설정 불러오기: 가상·실거래 계좌 설정을 시험 입력으로 복사. 이 설정으로 가상 계좌 만들기: 결과의 설정을 `create` 에 그대로 전달(서버가 다시 검사).

### 10.4 결과 저장 (`results.py`)

`save(kind, name, input, output) -> rid`, `list_results()`, `get(rid)`, `rename`, `delete`. `rid = r_[0-9a-f]{12}`. 최대 50개, 1개 2MB. 비교는 화면이 최대 3개를 `get` 해서 겹쳐 그린다(시작을 100으로 맞춤).

## 11. 공개 판단 원리 페이지 `/principles` — ADR-0023

- **라우트** (`api/principles.py`): `render_template("principles.html")` 한 줄. Flask 말고는 아무것도 import 하지 않는다. 요청·세션을 읽지 않는다. 값도 넘기지 않는다.
- **틀**: `base.html` 확장, `{% set static_page = true %}`. `base.html` 은 이 값이 참이면 로그인 확인(`/api/session`)과 상태 확인(`/api/system_status`) 호출, 로그아웃 단추를 빼고 "로그인" 링크만 둔다. 이 페이지에만 CSP `connect-src 'none'` 을 더해 브라우저도 통신을 막는다.
- **자료**: `scripts/build_principles_data.py` 가 지어낸 봉에 실제 `decide`·`fills`·기법 코드를 돌려 `api/static/trading/principles-data.js`(`window.PRINCIPLES_DATA = {…}`)를 만든다. `.json` 은 `.gitignore` 에 걸리므로 `.js` 로 둔다. 난수는 `random.Random(고정값).random()` 만 쓰고, 종목 이름은 "예시 종목"이다. 숫자는 소수 2자리(체결가는 4자리). 파일은 600KB 이하. 줄여 적는 규칙은 스크립트 맨 위에 있다.
- **내용**: 기법 11개마다 설명(`MethodSpec` 문장 그대로), 수식, 설정값 표, **잘된 예와 안된 예**. 거르개·지키기는 짧은 예 하나씩이며, 같은 봉에서 그 규칙만 껐을 때의 결과(`without`)를 함께 넣어 "없었다면 어땠을지"를 보여 준다. 맨 앞에 판단 순서(6장) 그림 설명, 맨 위에 "지어낸 가격입니다. 이대로 하면 돈을 번다는 뜻이 아닙니다."
- **화면**: 시간 막대, 그 순간의 계산값, 위에서부터 차례로 통과 여부, 주요 장면 이동 단추(샀다/팔았다/안 샀다). 기법마다 `#m-<id>` 앵커. 계좌 화면의 "원리 보기"가 `/principles#m-vwap_reversion` 으로 간다.
- **VWAP 설정값 바꿔 보기**: 화면에서 다시 계산하지 않는다. N·M·손절 각 3단계(27가지)를 스크립트가 미리 계산해 넣고, 막대는 그 값만 고르게 한다. JS 에 매매 계산이 없으므로 파이썬과 어긋날 수 없다.

```json
{"built_from": "engine-1", "methods": [{"id": "vwap_reversion", "name": "VWAP 되돌림", "params": [...],
  "examples": [{"id": "good", "title": "잘된 예: 내려왔다가 돌아온 날", "bars": [[t,o,h,l,c,v], …],
    "lines": {"vwap": [...]}, "steps": [{"i": 12, "status": "buying", "reason": "…", "checks": [[라벨, 값, 기준, 1], …]}],
    "scenes": [{"i": 14, "label": "샀다"}], "variants": {"1.0|1.0|3": {"steps": […], "scenes": […], "result": 0.8}}}]}]}
```

메뉴: `nav_items` 에 `('/principles', 'book-open', '판단 원리', False)`. 활성 표시는 `/vwap/` 만 하위 주소까지 포함하도록 바꾼다.

## 12. 화면과 API

### 12.1 화면

| 주소 | 내용 |
|---|---|
| `/vwap/` | 현황. 실제 계좌 카드(주황 띠와 "실제 돈". 빨강은 이익 색이라 쓰지 않음), 가상 계좌 카드, 최근 사건, 알림. 비로그인이면 지금처럼 로그인 화면, `?next=` 유지 |
| `/vwap/real` | 실거래. 멈추기 단추 3개를 맨 위, 점검 결과, 보유·미체결, 종목별 이유, 설정, 옛 거래 기록 |
| `/vwap/paper` | 가상 계좌 목록, 만들기(3단계: 돈 → 종목 → 기법), 상세(`#p_…`) |
| `/vwap/lab` | 백테스트 3종 탭, 저장한 결과, 비교 |
| `/vwap/help` | 사용 설명서(`docs/vwap_user_guide.md`), 토스 키·비밀번호 변경(옛 화면에서 옮김) |

- 이익은 빨강, 손실은 파랑이고 항상 `+`/`−` 기호를 붙인다. 색만으로 뜻을 전하지 않는다. 서버에서 온 글자는 `textContent` 나 `escapeHtml` 로만 넣는다.
- 차트는 `vendor/lightweight-charts-5.4.0.standalone.production.js`. 출처 표시(`attributionLogo`)를 끄지 않는다. 현황 조회는 5초, 화면이 가려지면 멈춘다.
- JS 는 `api/static/trading/*.js` 로 나누고 템플릿에 긴 스크립트를 넣지 않는다.

### 12.2 공통 규칙

- 앞부분 주소 `/vwap/api/trading`. 모두 관리자 세션 쿠키만 받는다(API 토큰은 받지 않는다). 블루프린트 `before_request` 한 곳에서 확인하므로 경로를 더해도 빠지지 않는다. 응답은 `{"ok":true,"data":…}` 또는 `{"ok":false,"error":{"code","message","fields":[{"path","message"}]}}`.
- **상태를 바꾸는 요청** (`origin_guard.py`, 블루프린트 `before_request`): `Content-Type: application/json` 만(415), 본문 64KB 이하(413). `Sec-Fetch-Site` 가 있으면 `same-origin` 이어야 한다(브라우저가 붙이고 스크립트가 바꿀 수 없는 값이라 터널 설정에 기대지 않는다). 없으면 `Origin` 의 호스트(포트 포함)가 `request.host` 와 같아야 한다. 둘 다 없거나 다르면 403 `BAD_ORIGIN`. 터널이 TLS 를 끝내 프로토콜은 다르게 보이므로 호스트만 비교한다. `X-Forwarded-Host` 는 믿지 않는다.
- 공통 오류: 401 `LOGIN_REQUIRED`, 403 `BAD_ORIGIN`/`PASSWORD_WRONG`, 404 `NOT_FOUND`(형식이 틀린 번호도 같은 응답), 409 `REV_CONFLICT`/`RUNNING`/`LIMIT_REACHED`, 422 `INVALID`, 429 `THROTTLED`, 503 `DATA_UNAVAILABLE`.
- 번호 형식: 계좌 `real` 또는 `p_[0-9a-f]{8}`, 결과 `r_[0-9a-f]{12}`, 작업 `j_[0-9a-f]{12}`. 서버가 만들고(`secrets.token_hex`), 파일 경로에 쓰기 전에 정규식 전체 일치로 확인한다.
- 비밀번호 확인은 `api.reauth.verify_admin_password` 를 쓴다(틀림 403, 제한 429).
- 로그인·로그아웃·`/vwap/api/config` 는 브라우저가 다른 사이트에서 보냈다고 알려 준 요청(`Sec-Fetch-Site`)을 거절한다(403 `bad_origin`). 로그인이 막히지 않게 `request.host` 에는 기대지 않는다. 로그인은 본문 16KB 까지만 읽고, 비밀번호가 없는 요청은 시도로 세지 않는다.
- 앱 전체의 본문 상한은 1MB(`MAX_CONTENT_LENGTH`, 413 `too_large`)다. 길이를 알리지 않은 요청(chunked)은 상한까지만 읽고 400(로그인은 401)으로 끝난다. 더 큰 파일을 받는 곳(주류 목록, 카드 서류)은 그 함수에서 따로 정한다.

### 12.3 API 표

| 메서드·경로 | 입력 | 결과(`data`)·특이 오류 |
|---|---|---|
| GET `/catalog` | - | 기법·거르개·지키기 목록, 설명, 값 범위, 기본값, 묶음(`presets: [{id,name,text,methods}]`). 화면은 이것으로 입력칸을 만든다 |
| GET `/symbols?market=&q=` | q 1~20자 | `[{symbol,name,type}]` 최대 20. 503 |
| GET `/overview` | - | 계좌별 `{id,kind,name,market,archived,running,buy_paused,selling_all,auto_stop,equity,return_pct,hold_pct,day_pnl,positions,reason}`. 보관한 계좌는 마지막 값으로 함께 준다(화면은 접어 두고 다시 꺼내기를 보여 준다) |
| GET `/accounts/<id>` | - | 설정, 실행 상태, 현금, 보유(산 기법·손절가·목표가), 미체결, 최근 판단(6장 JSON)과 그 시각 `decided_at`, 장부의 마지막 번호 `seq`(바뀌었을 때만 기록·성적을 다시 읽음), 종목마다 지금 가격 `prices`(가졌거나 주문을 건 종목은 1분마다, 나머지는 판단할 때마다 바뀜), 종목 이름 `names`(목록에서 뺀 종목도 남음), 꺼져 있던 구간. 판단한 뒤에 사거나 판 종목은 다음 판단까지 `decision.symbols` 에 줄이 없고 보유의 `reason` 이 빈 글자다 |
| GET `/accounts/<id>/ledger?before=&limit=` | limit 1~200 | 장부 최신순, `next_before` |
| GET `/accounts/<id>/stats` | - | 기법별·종목별 성적(판 것 `pnl`, 안 판 것 `open_pnl`), 자산 곡선 `curve[{ts, equity, invested, hold_pct}]` |
| GET `/accounts/<id>/bars?symbol=&bar=` | 목록·보유 종목만 | 차트용 봉과 체결 표시. 최대 400봉 |
| POST `/accounts` | `{config, cash}` | 201 계좌. 409 `LIMIT_REACHED` |
| POST `/accounts/<id>/config` | `{config, rev, password?}` | 새 `rev`. 409 `REV_CONFLICT`. 실거래에서 위험이 커지면 403 `PASSWORD_REQUIRED`+바뀐 항목 |
| POST `/accounts/<id>/cash` | `{op:"deposit"\|"withdraw", amount}` | 가상만. 422 현금 부족 |
| POST `/accounts/<id>/run` | `{action:"start"\|"stop"\|"pause_buy"\|"resume_buy"\|"sell_all_stop", acknowledge?, password?}` | 실행 상태(`run`). 자동으로 멈춘 계좌는 `acknowledge: true`(까닭을 확인함)가 있어야 켜진다(없으면 409 `AUTO_STOPPED`). 409 `LIMIT_REACHED`·`STOPPED`·`BUSY`. 실거래 `start`·`resume_buy` 는 비밀번호, 409 `PREFLIGHT_BLOCKED`+점검 목록, `LEGACY_RUNNING` |
| POST `/accounts/<id>/sell` | `{symbol}` | 봇이 가진 그 종목을 지금 가격에 판다(가상·실거래). 비밀번호 없음. 404 보유하지 않음 |
| POST `/accounts/<id>/reset` · `/copy` · `/archive` · `/delete` | `{cash}` · `{name}` · `{archived}` · `{confirm_name}` | 가상만. 켜져 있으면 409 `RUNNING` |
| GET `/real/preflight` | - | `{items, blocked, checked_at}` (조회만, 5초 기억). 켜져 있으면 409 `RUNNING` |
| GET `/real/import` | - | 예전 봇의 설정을 옮기면 어떻게 되는지 `{available, config, notes}` (읽기만) |
| POST `/real/create` | `{market, from_legacy}` | 201 계좌(꺼짐, 기법 모두 꺼짐, 금액 비움. 켤 수 없는 상태라 비밀번호 없음). 422 이미 쓰는 계좌가 있음 |
| POST `/real/orders/<local_id>/resolve` | `{is_bot_order: bool, order_id?, password}` | 접수됐는지 모르는 주문에 답함. 비슷한 주문이 여럿이면 `order_id` 필요. 409 `RESOLVED` |
| POST `/real/orders/<local_id>/settle` | `{password}` | 토스가 모른다고 하는 주문을, 앱에서 끝난 것을 확인한 뒤 끝냄. 아직 걸려 있으면 422, 409 `RESOLVED`·`BUSY` |
| POST `/real/match` | `{symbol, password}` | 수량이 맞지 않아 잠긴 종목의 기록을 계좌 수량에 맞춤. 409 `RESOLVED`·`BUSY` |
| POST `/real/take-over` | `{symbol, password}` | 봇에서 빼기. 봇이 산 종목을 기록에서 빼고 사용자가 직접 관리. 404(봇이 가지지 않은 종목), 409 `BUSY` |
| POST `/lab/dca` · `/lab/swing` · `/lab/swing/grid` · `/lab/manual` | 10장 자료형 | 결과 JSON 과 저장할 때 쓸 번호 `source`(최근 20개, 1시간). 422, 503, 동시에 1개(429 `BUSY`) |
| GET `/lab/bars?market=&symbol=&start=&end=` | 최대 5,000봉 | 조건을 정하기 전에 보는 일봉 `{bars: [[날짜,시,고,저,종,거래량], …], notes, truncated}`. 503 |
| POST `/lab/method` | `{config, cash, start, end}` | 202 `{job_id}`. 409 `BUSY` |
| GET `/lab/jobs/<job_id>` · POST `…/cancel` | - | `{state:"downloading"\|"running"\|"done"\|"failed"\|"canceled", pct, message, result?}` |
| GET `/lab/results` · `/lab/results/<rid>` | - | 목록 · 하나 |
| POST `/lab/results` · `…/<rid>/rename` · `…/<rid>/delete` | `{kind, name, source}` · `{name}` · - | `source` 는 서버가 기억한 최근 결과 번호. 화면이 보낸 결과 숫자는 저장하지 않는다 |
| GET `/legacy/trades?mode=&limit=` | mode `real`·`virtual_1`~`3`, limit 1~200 | 옛 봇의 거래 기록(읽기 전용, 최신순). 화면은 실거래·가상매매 맨 아래에 접어 둔다. 기록이 없으면 빈 목록 |
| GET `/events?limit=&account=` | limit 1~200, account 는 계좌 번호(없으면 전부) | 사건 목록 최신순 `[{ts, account_id, type, level, text, data}]` |

비밀번호·토스 키 변경은 기존 `/vwap/api/config` 를 쓴다. GET 은 `toss_client_id`, 가린 `toss_client_secret`·`toss_account_seq`, `real_auto_stop` 만 준다(`{"status","config"}`). POST 는 토스 키 세 개와 `new_admin_password`·`current_password` 만 받고, 그 밖의 칸이 있으면 400 이며 아무것도 저장하지 않는다. 토스 **계좌**는 새 실거래가 켜져 있거나, 끝나지 않은 주문이나 봇이 산 종목이 남아 있거나, 이를 확인할 수 없으면 바꿀 수 없다(409 `live_running`). 켜져 있을 때 바꾸면 봇이 모두 팔린 것으로 알고 기록에서 빼고, 꺼 두고 바꾼 뒤 켜면 새 계좌에 있는 사용자의 같은 종목을 자기가 산 것으로 알고 팔기 때문이다. 키만 바꾸는 것은 언제든 된다. 원래 계좌로 되돌리는 길은 막지 않는다(`LiveHub.leaves_account`): 봇이 매매하던 키와 순번으로 바꾸는 것, 지금 등록된 것이 이미 봇의 계좌가 아닌 때. 토스가 확인해 주지 않는 동안 그 밖의 변경은 막는다.

### 12.4 바깥 연결부

- **CSP** (`flask_app.py`): 기본에서 cdnjs·tradingview 를 뺀다. `/settlement` 응답에만 cdnjs 를 더한다(정산 화면 파일은 고치지 않음). tradingview 는 어느 화면에도 허용하지 않는다. `/principles` 는 `connect-src 'none'`. 판단 원리와 새 주식 화면(`STRICT_SCRIPT_PAGES`)은 화면에 적힌 스크립트 중 요청마다 새로 만드는 nonce 가 붙은 것만 실행한다. 그래서 이 화면들에는 `onclick` 같은 속성과 nonce 없는 `<script>` 를 적지 않고, 공통 틀(`base.html`)의 단추는 `data-click` 에 정해 둔 함수 이름을 적는다. 다른 화면은 속성에 코드를 적는 곳이 많아 `'unsafe-inline'` 을 그대로 둔다. nonce 를 함께 보내면 브라우저가 `'unsafe-inline'` 을 무시하므로 그 화면들에는 nonce 를 보내지 않는다.
- **홈 요약** (`api/home_summary.py` `_bot_items`): `core.trading.status.home_items() -> [{"name","running","reason"}]` 를 쓴다. 모양이 같아 `index.html` 은 그대로다. 새 실제 계좌가 없는데 `real_auto_stop` 이 있으면 "예전 실거래" 한 줄을 더한다. 현황 화면(`home.js`)도 같은 규칙이며, 새 실제 계좌가 없으면 "아직 설정하지 않았습니다"를 보여 준다.
- **알림·사건** (`notify.py`): `data/trade_accounts/events.jsonl`(2MB 회전, `account_id` 포함). Discord 는 옛 `DiscordNotifier`(큐·60초 중복 억제·`VWAP_CHANNEL_ID`)를 그대로 쓴다. 실거래: 체결, 손절, 자동 정지, CRITICAL. 가상: 자동 정지와 하루 요약(`trades` 를 고르면 체결도). 문구에 계좌 번호·잔고 전체를 넣지 않는다.
- **서버 시작**: `butler_pro.py` 가 서버로 뜰 때(`__main__`) `api.vwap_api.start_accounts()` 를 한 번 부르고, 이것이 옛 켜짐 표시를 정리한 뒤(9.4장) `core.trading.status.start_all()` 을 부른다. Discord 에 연결되기 전에 켠다(연결이 안 돼도 손절은 돌아야 한다). 모듈을 불러오는 것만으로는 켜지 않는다. 시험이나 도구가 같은 계좌 파일을 함께 쓰지 않게 하기 위함이다. 실패해도 웹 서버는 뜬다.
- **유지할 이름**: `vwap_api.admin_required`, `vwap_api.login_throttle`, `/vwap/login`, `/vwap/logout`, `reauth.verify_admin_password`.

### 12.5 데이터 파일

폴더 이름은 `core/trading`, `api/static/trading` 과 겹치지 않게 한다. sync 와 백업의 제외 규칙이 경로 조각 이름으로도 맞춰 보기 때문에, `trading` 을 제외 목록에 넣으면 코드가 배포되지 않는다.

```
data/trade_accounts/<계좌>/account.json   설정(rev 포함)            data/trade_accounts/results/<rid>.json
                          run.json       {"running","buy_paused","sell_now":[],"stop_when_flat","auto_stop":{"code","text","at"}|null}
                          hold.json      처음 켠 때의 종목별 가격("그냥 보유했다면"의 기준)
                          state.json     보유 부가정보·미체결·하루 기준. 다시 만들 수 있는 것
                          ledger.jsonl   장부(정본)                 data/trade_accounts/events.jsonl
                          equity.jsonl   30분마다·마감 자산             data/trade_accounts/trash/
                          audit.jsonl    설정 변경 기록(누가·언제·무엇을, 비밀값 없음)
             real/orders.jsonl, real/emergency.jsonl, real/live.lock
data/trade_cache/  daily/*.npz  minute/*.npz  symbols_*.json  calendar_*.json  fx.npz  jobs/
```

| 대상 | git | S9 전송 | 암호화 백업 |
|---|---|---|---|
| `data/trade_accounts/` | 제외(`/data/trade_accounts/` 추가) | 제외(`"data/trade_accounts"`, `"data/trade_accounts/*"`) | **포함**(자동) |
| `data/trade_cache/` | 제외(`/data/trade_cache/` 추가) | 제외(같은 방식) | 제외(`EXCLUDED_DIRS` 에 `trade_cache`) |
| `data/vwap_events_*.jsonl*` (옛 파일) | 첫 묶음에서 `/data/*.jsonl*` 추가(`data/bars/` 는 이미 제외) | 이미 제외 | 지금대로 |
| `api/static/trading/*.js`, `principles-data.js` | 포함 | 포함 | 해당 없음 |

- **저장**: JSON 은 임시 파일 → `fsync` → `os.replace`. JSONL 은 한 줄 추가 후 `flush`, 실거래의 `ledger`·`orders`·`emergency` 는 `fsync` 까지.
- **손상**: `account.json`·`run.json` 이 깨지면 `.corrupt-<시각>` 사본을 두고 그 계좌를 켜지 않는다(기본값으로 덮지 않음). `state.json` 이 깨지면 장부에서 다시 만들고 미체결은 취소로 본다(실거래는 `orders.jsonl` 에서 복구). `ledger.jsonl` 의 **마지막 줄만** 깨졌으면 사본을 남기고 그 줄을 버린다. 중간이 깨졌거나 `seq` 가 건너뛰면 계좌를 잠그고 알린다.
- 계좌 시작 때 `replay(ledger)` 의 현금·보유와 `state.json` 을 비교하고, 다르면 장부를 따른다.
- **복원**: `scripts/restore_backup.py` 가 복원한 `trade_accounts/*/run.json` 의 `running` 을 모두 끄고 `auto_stop` 을 `RESTORED` 로 채우도록 고친다.

### 12.6 S9 예산 (추정. 묶음마다 재서 이 표를 고친다)

| 항목 | 계산 | 값 |
|---|---|---|
| 1분봉 호출 | 계좌 5×종목 20 = 최대 100종목. 보유·미체결 25개는 매분, 75개는 5분마다 | 평균 분당 40회, 가장 몰릴 때 100회. 한도(초당 16) 안에서 약 7초 |
| 실거래 호출 | 5초마다 미체결 1 + 현재가 1(200종목까지 한 번에) | 분당 24회 |
| 처음 켤 때 | 종목마다 하루 2쪽: 5분봉 약 12쪽(6거래일), 15분봉 약 32쪽(16거래일), 일봉 2쪽. 가상 실행기는 한 주기에 종목마다 지난 거래일 2일씩만 채운다(`max_fetch`) | 100종목이면 5분봉 1,300회 약 80초, 15분봉 3,200회 약 200초. 저장해 두므로 다음부터는 새 거래일만 |
| 판단 계산 | 이 PC 실측 종목마다 0.15ms(지표를 이어 쓸 때), S9 는 1ms 안팎으로 예상. 가상 실행기는 봉이 바뀔 때마다 지표를 새로 계산하므로 종목당 5~20ms 로 잡는다 | 100종목 0.5~2초 |
| 메모리 | 100종목×(1분봉 하루 390개×며칠+일봉 300)×48바이트 | 5분봉 400개(6거래일) 약 13MB, 15분봉 400개(16거래일) 약 31MB |
| 기법 시험 | 종목×봉 60,000, 기법·거르개 전부 켬. 이 PC 실측 12.5초, 메모리 95MB(2026-12-25, 종목 10개×5분봉×76거래일, 프로세스 시작부터 끝까지) | S9 는 40~100초로 예상. 제한 300초 |

2026-12-24 S9 실측(참고): numpy·pandas import 0.9초, 20,000봉 지표(EMA·표준편차·평균·ATR) 15ms, 파이썬 반복문 20,000봉 10ms, 남은 메모리 3.2GB. 이 PC 보다 3~8배 느리다.

가상 한 바퀴가 20초를 넘으면 경고 사건을 남긴다. 45초를 3번 연속 넘으면 장중 새 계좌 시작을 거부한다.

## 13. 시험 목록

위치 `scripts/test_trading_*.py`. 기존 방식대로 소켓 연결을 막고 횟수를 세며, 데이터 폴더를 임시 폴더로 바꾸고, 운영 `data/` 해시가 그대로인지 확인한다. 이름을 하나씩 적어 실행한다.

| 파일 | 확인할 것 |
|---|---|
| `test_trading_engine.py` | E-1 뒤 봉을 잘라도 같은 판단(모든 기법·거르개). E-2 같은 입력 같은 출력, 입력 불변. E-3 판단 순서 1~10 각각, 팔기를 누른 종목. E-4 자리 배정 순서와 이유. E-5 재주문 문턱·시간. E-6 주문 상한이 손절을 막지 않음. E-7 기법을 꺼도 매도는 계속. E-8 목록에서 뺀 보유 종목 관리. E-9 import 규칙 |
| `test_trading_methods.py` | 기법마다 사는 예·안 사는 예·파는 예·자료 부족. `vwap_reversion` 이 (본전 규칙을 끄고) 옛 `VwapStrategy.get_signals` 와 같은 신호. 설정 범위 양 끝 |
| `test_trading_fills.py` | 7.1 의 규칙마다. 미끄러짐·버퍼를 맞추면 `backtest/engine.py` 와 같은 거래. 본전 가격 |
| `test_trading_ledger.py` | 다시 계산하면 같은 현금·보유, 같은 `ref` 두 번, 음수 거부, 마지막 줄·중간 줄 손상, `reset` |
| `test_trading_toss_client.py` | 스레드 20개가 토큰 1번만 발급. 401 코드별 재시도 1번. 토큰 다툼. 429 `Retry-After`. 우선순위. 옛 `TossBroker` 2개가 함께 써도 서로 무효로 만들지 않음. 로그에 비밀값 없음 |
| `test_trading_market_data.py` | 끝→시작 시각, 5·15분 합치기(빈 분, 장 시작 칸, 단일가), 휴장·서머타임·조기 마감, 출처 섞지 않기, 같은 요청 합치기 |
| `test_trading_principles.py` | 비로그인 200. 로그인 여부와 응답이 바이트까지 같음. `builtins.open` 을 감시해 `data/`·`.env` 를 열지 않음. 라우트 모듈 import 목록. 페이지와 `principles*.js` 에 `/api/`, `/vwap/api`, `fetch(`, `XMLHttpRequest` 없음. CSP. 자료를 다시 만들면 같음(글자·구조는 완전히, 숫자는 1e-4 이내) |
| `test_trading_lab.py` | 손으로 계산한 작은 예(정기 매수·사팔사팔·직접 찍기). 휴장 매수일, 말일, 정수 주 이월, 환율, 배당, XIRR. 손절 먼저. 간격표 상한 |
| `test_trading_job.py` | 자식 환경변수 허용 목록(가짜 비밀값이 안 보임), 자식 import 목록, 시간 초과 kill, 동시 1개, 취소, 재시작 뒤 실패 처리 |
| `test_trading_paper.py` | 분할·병합(장부 `split`, 가짜 손절 없음, 사팔사팔의 판 가격), 팔기·모두 팔고 끄기, 그냥 보유 기준. 같은 봉을 주면 가상과 기법 시험이 같은 거래(1분 판단 봉). 재시작 이어짐, 꺼져 있던 구간, 계좌 하나의 예외 격리, 설정 충돌, 삭제·보관·상한 |
| `test_trading_api.py` | 모든 경로 비로그인 401. 상태 변경에 Origin 없음·다름 403, 같음 통과. 번호 형식·경로 벗어나기, 크기, 형식. 이름에 태그를 넣어도 글자로만. 비밀번호 필요한 변경 전부 |
| `test_trading_live.py` | 가짜 토스 서버로: 부분 체결, 응답 유실 뒤 같은 키 재요청, 9분 뒤 잠금, 재시작 복구, 취소 중 체결, 반대 주문 409, 사용자 보유 섞임, 외부 매도, 가격 2번 확인, 장 끝 취소, 하루 손실 정지가 재시작 뒤에도 유지, 저장 실패, 1억 원 미만, 옛 봇 상호 배제, 이관 |
| `test_trading_emergency.py` | 9.2 비상 손절 규칙 1~6 |

기존 시험은 지우는 기능의 것만 5단계에서 함께 지운다. 묶음마다 `test_auth_boundary`, `test_home_and_headers`, `test_vwap_auto_stop_persist`, `test_vwap_untrusted_candles`, `test_vwap_reliability`, `test_backup_service` 를 이름을 적어 다시 돌린다.

## 14. 작업 묶음과 파일 소유

앞 묶음이 끝나고 검토된 뒤 다음을 시작한다. 같은 칸의 파일은 그 묶음만 고친다.

| 묶음 | 담당 | 파일 | 끝난 기준 |
|---|---|---|---|
| **1A** 엔진 뼈대 | 시니어 | `models, config_schema, storage, indicators, methods/base, methods/registry, guards, engine, fills, ledger`, `vwap_reversion`, `swing_repeat`, 해당 시험, `.gitignore` | 엔진·체결·장부 시험 통과, 옛 엔진과 같은 거래 |
| **1B** 기법·거르개 | 주니어 | `methods/intraday, methods/daily, methods/registry`(등록·묶음), `filters`, `test_trading_methods` | 5장 수식대로, 설명 문장 포함. 사팔사팔(`swing_repeat`)은 1A 가 만든다 |
| **1C** 토스 연결 | 시니어 | `toss_client`, `core/vwap/broker.py`(전송부만), 시험 | 기존 VWAP 시험 통과 |
| **1D** 시세 | 주니어 | `market_time, market_data`, `backup_service.EXCLUDED_DIRS`, 시험. `sync_s9.py`(별도 저장소) 제외 목록 | 8.2장 |
| **1E** 판단 원리 자료·라우트 | 주니어 | `build_principles_data.py, principles-data.js, api/principles.py`, `flask_app.py`(등록·CSP), 시험 | 격리 시험 통과 |
| **1F** 판단 원리 화면 | UI | `principles.html, principles.js, base.html` | 휴대폰·어두운 화면 확인 |
| **2A** 정기 매수·사팔사팔 | 주니어 | `lab/dca, lab/swing, lab/metrics, lab/results`, `test_trading_lab` | 손 계산 예와 일치 |
| **2B** 기법 시험·작업 | 시니어 | `lab/method_test, lab/worker, lab/job`, `test_trading_job` | 격리·제한 시험 |
| **2C** 시험 API | 주니어 | `origin_guard, trading_api`(공통+lab), `trading_pages` | 12.2·12.3장 |
| **2D** 백테스트 화면 | UI | `trading_lab.html, lab.js, common.js` | - |
| **3A** 계좌·가상 실행기 | 시니어 | `accounts, paper_runner, notify, status`, `ledger`(`split` 추가), `restore_backup.py`, `home_summary.py`(`_bot_items`), 시험 | 가상=시험 일치 |
| **3B** 계좌 API | 주니어 | `trading_api`(계좌), 시험 | - |
| **3C** 현황·가상 화면 | UI | `trading_home.html, trading_paper.html, trading_help.html, home.js, paper.js` | 옛 가상 봇 화면 대체 |
| **4A** 실거래 | 시니어 | `live_*`, `legacy_import`, `vwap_api.py`(시작·복구 부분), 시험 | 가짜 서버 시험 전부 |
| **4B** 실거래 API | 주니어 | `trading_api`(실거래) | - |
| **4C** 실거래 화면 | UI | `trading_real.html, real.js` | - |
| **4D** 비상 손절 | 시니어 | `live_runner`(비상 손절 부분), 시험 | **이번 개편에는 넣지 않는다.** 4A 가 실제로 안정된 뒤 사용자와 따로 정한다 |
| **5A** 옛 기능 정리·문서 | 주니어 | 옛 화면·API·시험, `vwap_user_guide.md`, `CLAUDE.md`, Obsidian 안내서 | 9.4장 |
| **5B** 보안 검증 | 시니어(구현하지 않은 사람) | - | 계획 문서의 보안 원칙 항목별 확인 |

**첫 실거래 확인**(4A 배포 뒤, 사용자와 함께): 종목 1개, 1주, 총액을 아주 작게 해서 매수 → 취소 → 매수 → 매도까지 본다. 실제 주문 경로는 그때까지 명세와 가짜 응답으로만 검증된 상태다.

## 15. 확인하지 못한 것

| 내용 | 확인 방법 |
|---|---|
| S9 의 실제 계산 시간·메모리(12.6 은 추정) | 1A·2B·3A 배포 뒤 측정 |
| 터널을 거친 요청에서 `request.host` 가 공개 주소인지. `tunnel_manager` 는 Host 를 바꾸는 옵션을 쓰지 않음 | 2C 배포 직후 화면에서 저장 1번 |
| 토스 1분봉에 정규장 밖 봉이 섞이는 범위. 정규장 필터로 막지만 내려받기 횟수가 늘 수 있음 | 1D 배포 뒤 1종목 |
| 조건주문이 매도 가능 수량을 묶는지. 묶으면 봇의 매도가 거부될 수 있어 "취소 확인 뒤 매도"를 지킨다 | 4D 전에 1주로 |
| 국내 수수료 기본값, 환전 비용 | `/commissions`, 토스 앱 안내 |
| Yahoo 의 국내 배당 자료가 충분한지 | 2A 에서 표본 확인. 비면 "배당 자료 없음" 표시 |

확인됨(2026-12-24): 국내 호가 단위 표(`models.py`)는 2023-01-25 개편 뒤의 주식 기준과 같다. ETF·ETN 은 2,000원 미만 1원, 그 위는 5원이라 주식 단위로 맞춘 가격도 모두 받아들여진다(조금 거칠 뿐이다).
