"""실거래 실행기 (설계 9.2장, ADR-0021·0024). 실제 계좌 하나를 스레드 하나가 5초마다 처리합니다. 매매 조건은 여기에 없습니다(engine 만).

한 바퀴(run_once)
  주문 확인과 체결 기록 → 총액·보유 맞추기 → 새 거래일·분할 확인 → 현재가로 손절·하루 손실 감시 → 나가야 하는 종목 팔기
  → 판단 봉이 끝났으면 판단 → 취소와 매도 먼저, 매수는 나중

- 판단은 판단 봉이 끝난 뒤 한 번 합니다. 손절과 하루 손실은 그사이에도 현재가 두 번으로 확인해 바로 팝니다.
- 시세는 토스 것만 씁니다(_LiveData). 받지 못한 것은 '모름'이며, 모르면 사지 않습니다.
- 매수는 엔진이 정한 뒤에도 _room 이 총액·1회 최대·종목 수·현금·매수 가능액을 다시 셉니다.
- 저장 공간이 모자라면 새로 사지 않고 계속 다시 적어 봅니다. 자동 정지는 저장에 실패해도 멈춥니다(_dead).
- 꺼진 뒤에도 끝나지 않은 주문이 있으면 취소와 체결 기록은 끝까지 합니다. 끄거나 멈춘 뒤에는 돌던 바퀴도 새 주문을 내지 않습니다(_submit).
- 토스 키가 바뀌면 같은 계좌인지 확인할 때까지 그 계좌를 보지도 주문하지도 않습니다. 다른 계좌면 멈춥니다(_same_account).
- 토스 계좌는 장이 열리기 10분 전부터 끝난 뒤 15분까지만 봅니다(걸린 주문이 있으면 언제나).
- 화면용 조회(overview, snapshot, stats, ledger_page, chart)의 모양은 PaperHub 와 같고, snapshot 에 실거래 칸이 더 있습니다.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, replace

from core.trading import engine, fills, live_lease, live_preflight, storage
from core.trading import market_time as mt
from core.trading.accounts import AccountError, Book, equity_of
from core.trading.config_schema import MAX_ORDER_AMOUNT, default_config, validate_config
from core.trading.guards import stop_line
from core.trading.lab.method_test import index_symbol
from core.trading.live_orders import (AID, MINE, OTHER, WAIT, BoundClient, LiveOrder, OrderDesk, RealStore, new_id, number,
                                      public_order, read_buying_power, read_holdings, read_sellable, sell_piece, toss_name)
from core.trading.market_data import CLOSE_DELAY_SEC, get_market_data
from core.trading.models import AccountConfig, Cost, MarketDay, MarketView, PendingOrder, RunFlags, round_price
from core.trading.notify import called
from core.trading.paper_runner import (ASK_SEC, EQUITY_SEC, GAP_SEC, HINT, JUMP, TRUST_SEC, PaperHub, _boundary, _flags,
                                       _Job, _name, _Runtime, _same_rules, _split_ratios)
from core.trading.toss_client import LIVE, get_toss_client

logger = logging.getLogger("vwap_bot")

TICK_SEC, IDLE_SEC = 5, 30
QUOTE_AGE_SEC = 60          # 이보다 오래된 체결가는 지금 가격으로 보지 않습니다
BAR_AGE_SEC = 180           # 현재가가 없을 때 대신 쓸 1분봉의 나이
QUIET_SEC = 600             # 가진 종목에 이만큼 새 체결이 없으면 하루 한 번 알립니다(거래가 뜸한 것인지 시세가 멈춘 것인지 봇은 모름)
HOLDINGS_SEC, HOLDINGS_OLD_SEC = 60, 180
HURRY_SEC = TICK_SEC - 1    # 팔려는데 팔 수량이 모자란 종목은 바퀴마다 계좌를 보고, 이만큼 사이를 두고 두 번 모자라면 고칩니다
UNSEEN_SEC = 600            # 산 뒤 토스의 보유에 한 번도 다 보이지 않았거나 걸린 주문이 있으면 이만큼 기다립니다(조회가 늦는 것일 수 있음)
BUY_END_SEC = 600           # 장이 끝나기 이만큼 전부터 새로 사지 않고 걸린 매수도 취소합니다
EXIT_RETRY_SEC, EXIT_SLOW_SEC, EXIT_FAST_TRIES = 5, 60, 3
OFF_WARN_SEC = 60           # 껐는데 이만큼 지나도 취소를 확인하지 못하면 알림
SOLD_WARN_SEC = 120         # 시장가 매도가 이만큼 끝나지 않으면 알림
BEFORE_OPEN_SEC, AFTER_CLOSE_SEC = 600, 900
REFUSED_MAX, REFUSED_REST_SEC = 3, 1800     # 토스가 한 종목의 매수를 이만큼 이어서 거절하면 쉽니다
SAVE_SEC = 60
REPEAT_SEC = 1800           # 같은 알림을 다시 보내는 간격

LOCK_TEXT = {
    "USER_ORDER": "직접 낸 반대 주문이 걸려 있어 봇의 주문이 거절됐습니다. 그 주문이 끝나거나 취소되면 이어서 합니다.",
    "SPLIT": "액면분할이나 병합이 있었는지 확인하고 있습니다.",
    "MISMATCH": "토스 계좌의 수량이 봇의 기록보다 적은데 까닭을 확인할 수 없습니다. 화면에서 수량을 맞춰 주세요.",
    "ORDER": "확인되지 않은 주문이 있습니다.",
}
CHECKING_ACCOUNT = "토스 키가 바뀌어 같은 계좌인지 확인하고 있습니다. 확인될 때까지 사고팔지 않습니다(손절도 멈춤)."
OTHER_TODO = "봇이 산 종목과 걸린 주문은 원래 계좌에 그대로 있습니다. 손절도 하지 않으니 토스 앱에서 확인하고, 원래 계좌의 키로 되돌린 뒤 다시 켜 주세요."
LOST_TODO = "봇이 산 종목의 손절도 하지 않으니 토스 앱에서 확인해 주세요. 봇이 마지막으로 주문할 때 쓰던 키로 되돌리거나, 종목마다 '더 보기'의 '봇에서 빼기'를 누른 뒤 다시 켜 주세요."
_REJECT = {
    "insufficient-buying-power": "토스 계좌에 살 수 있는 돈이 모자랍니다.", "order-hours-closed": "지금은 주문을 받지 않는 시간입니다.",
    "stock-restricted": "거래가 제한된 종목입니다.", "price-out-of-range": "주문할 수 있는 가격 범위를 벗어났습니다.",
    "opposite-pending-order-exists": "반대 방향의 주문이 걸려 있습니다.", "account-restricted": "토스 계좌의 거래가 제한돼 있습니다.",
    "order-limit-exceeded": "토스의 주문 횟수 한도에 닿았습니다.", "max-order-amount-exceeded": "토스의 1회 주문 금액 한도를 넘었습니다.",
    "confirm-high-value-required": "한 번에 1억 원이 넘는 주문은 봇이 내지 않습니다.",
    "order-type-not-allowed": "지금은 이 방식의 주문을 받지 않는 종목입니다.", "market-not-supported-for-stock": "토스에서 사고팔 수 없는 종목입니다.",
    "investor-exchange-not-integrated": "토스 앱에서 국내 주식의 주문 거래소를 '통합(SOR)'으로 바꿔야 합니다.",
    "prerequisite-required": "토스 앱에서 먼저 동의하거나 신청해야 하는 일이 있습니다.",
}


class _LiveData:
    """market_data 를 실거래 우선순위로만 부르고, 토스에서 온 것이 아니면 받지 못한 것으로 봅니다."""

    def __init__(self, data, now):
        self.data, self._now = data, now
        self.ok: dict[tuple, float] = {}            # (시장, 종목) → 판단 봉을 마지막으로 제대로 받은 때

    @staticmethod
    def _toss(bars):
        return bars if bars is not None and bars.source == "toss" else None

    def market_day(self, market, date, *_):
        return self.data.market_day(market, date, LIVE)

    def minute_bars(self, market, symbols, since, *_):
        found = self.data.minute_bars(market, symbols, since, LIVE) or {}
        return {s: bars for s, bars in found.items() if self._toss(bars) is not None}

    def decision_bars(self, market, symbol, bar, count, *_, max_fetch=None):
        bars = self._toss(self.data.decision_bars(market, symbol, bar, count, LIVE, max_fetch=max_fetch))
        if bars is None or not len(bars.t):
            return None
        self.ok[(market, symbol)] = self._now()
        return bars

    def daily_bars(self, market, symbol, days, *_):
        return self._toss(self.data.daily_bars(market, symbol, days, LIVE))

    def price_adjustment(self, market, symbol, day, *_):
        return self.data.price_adjustment(market, symbol, day, LIVE)

    def last_prices(self, symbols):
        return self.data.last_prices(symbols, LIVE)


@dataclass
class _Now:
    """한 바퀴 동안 쓰는 것."""
    now: float
    cfg: AccountConfig
    error: str | None
    run: object
    day: MarketDay | None
    flags: RunFlags = RunFlags()
    m: int = 0                      # 지금 분의 시작(이 앞의 1분봉은 모두 끝났음)
    power: float | None = None      # 이번 바퀴에 남은 매수 가능액
    asked_power: bool = False


class LiveHub(PaperHub):
    """실제 계좌의 실행기. 토스에 묻는 동안 계좌 락을 잡지 않습니다."""

    def __init__(self, store: RealStore, client=None, data=None, notifier=None, now=time.time, sleep=time.sleep):
        self.data = _LiveData(data if data is not None else get_market_data(), now)
        self.client = client if client is not None else get_toss_client()
        super().__init__(store, data=self.data, notifier=notifier, now=now)
        self.account = BoundClient(self.client)
        self.account.keys = ""                      # 계좌를 확인하기 전에는 읽지도 주문하지도 않습니다(_same_account)
        self.desk = OrderDesk(store, self.account, now, sleep, self._alert, self._on_fill)
        self._wake = threading.Event()
        self._start_lock = threading.Lock()
        self._closing = False                       # 하루 손실로 멈춘 뒤 남은 종목을 파는 중(이 프로세스에서만)
        self._elsewhere = False                     # 다른 프로세스가 실거래를 돌리고 있었음. 이 서버를 다시 켤 때까지 아무것도 하지 않습니다
        self._told: dict[tuple, float] = {}
        self._quotes: dict[str, list[tuple[float, float]]] = {}     # 종목 → 최근 두 번의 (받은 때, 가격)
        self._blind: dict[str, int] = {}
        self._traded: dict[str, float] = {}         # 가진 종목 → 토스가 알려 준 마지막 체결의 때(오늘 장이 열린 때부터 셈)
        self._held: dict[str, float] | None = None  # 토스 계좌의 보유
        self._held_at = -math.inf
        self._unseen: dict[str, float] = {}         # 토스 계좌에서 확인하지 못하기 시작한 때
        self._short: dict[str, tuple] = {}          # 계좌 수량이 장부보다 적은 종목 → (처음 본 때, 그때 모자란 수량, 그때의 장부 수량)
        self._hurry: set[str] = set()               # 팔려는데 팔 수 있는 수량이 모자랐던 종목
        self._tries: dict[str, list] = {}           # 종목 → [매도 실패 횟수, 다음에 해 볼 때]
        self._refused: dict[str, tuple] = {}        # 거부된 종목 → (그때의 판단 봉, 이어진 횟수, 때)
        self._why: dict[str, str] = {}              # 살 조건은 됐지만 마지막 확인에서 사지 않은 까닭
        self._minute = -1
        self._again = False                         # 취소를 기다리느라 다 하지 못해 다음 바퀴에 다시 판단
        self._dirty = False
        self._disk_bad = False                      # 이번 바퀴에 저장하지 못했음
        self._stops = 0
        self._cannot_save = False                   # 저장하지 못한 뒤 아직 다시 저장해 보지 못했음(화면에 보여 줌)
        self._saved_at = -math.inf
        self._off_at: float | None = None
        self._off_error = False
        self._doubt = ""                            # 지금 연결된 토스 계좌를 확인하지 못하고 있으면 그 문장
        live_lease.register("new", self.alive)

    # ================================================================ 알림과 저장
    def _alert(self, code: str, text: str, symbol: str | None = None, level: str = "critical") -> None:
        """같은 일은 30분에 한 번만 알립니다. 종목 하나의 일은 종목 코드로 시작하는 문장이고, 이름은 여기서 붙입니다."""
        now, key = self._now(), (code, symbol)
        if now - self._told.get(key, -math.inf) < REPEAT_SEC:
            return
        self._told[key] = now
        if symbol and text.startswith(symbol):
            text = self._called(symbol) + text[len(symbol):]
        self.events.live(AID, self._title(), code, text, symbol, level)

    def _called(self, symbol: str) -> str:
        try:
            return called(symbol, self.store.book(AID).memo.get("names", {}).get(symbol, ""))
        except AccountError:
            return symbol

    def _title(self) -> str:
        try:
            return self.store.meta(AID).name
        except AccountError:
            return "실거래"

    def _save(self, work, *args) -> bool:
        """파일에 쓰는 일. 저장하지 못했으면 False 이고, 이번 바퀴에는 새로 사지 않습니다."""
        try:
            work(*args)
            return True
        except (OSError, storage.CorruptFileError) as e:
            logger.error(f"[실거래] 저장하지 못했습니다({type(e).__name__})")
        except AccountError as e:
            if e.code != "SAVE_FAILED":
                raise
        self._disk_bad = self._cannot_save = self._dirty = True         # _dirty: 바퀴 끝에 저장이 되는지 다시 해 봅니다
        self._alert("SAVE_FAILED", "저장 공간이 모자라거나 파일에 쓸 수 없어 새 주문을 내지 못합니다(손절 포함). 저장 공간을 확인해 주세요.")
        return False

    def _on_fill(self, order: LiveOrder, fill) -> None:
        book = self.store.book(AID)
        book.memo.setdefault("trades", [0, 0])[fill.side == "SELL"] += 1
        self._short.pop(fill.symbol, None)          # 봇이 사고판 것이 섞였을 수 있어 처음부터 다시 봅니다
        self._dirty = True
        if fill.side == "SELL":
            self._tries.pop(fill.symbol, None)
        try:
            cfg = self.store.get_config(AID)
        except AccountError:
            cfg = self._rt[AID].cfg if AID in self._rt else None
        if cfg is not None:
            self.events.fill(cfg, fill, book.memo.get("names", {}).get(fill.symbol, ""))
        if fill.side == "BUY" and not self._active():
            self._alert("BOUGHT_OFF", f"봇을 끈 뒤에 걸려 있던 매수 주문이 체결됐습니다({self._called(fill.symbol)} {fill.qty:g}주). 손절이 되지 않으니 직접 확인해 주세요.",
                        fill.symbol)

    # ================================================================ 켜기·끄기·팔기
    def _active(self) -> bool:
        return self._closing or self._is_on(AID)

    def ensure_mine(self) -> None:
        """바꾸는 일을 하기 전에 부릅니다. 다른 프로세스가 돌리고 있으면 파일과 주문이 그쪽의 것이고, 여기서 읽어 둔 것은 낡은 것입니다."""
        if self._elsewhere:
            raise AccountError("LEGACY_RUNNING", live_lease.OTHER_PROCESS + " 하나만 남긴 뒤 이 서버를 다시 켜 주세요.")

    def _need_on(self, aid: str) -> None:
        self.ensure_mine()
        if not self._is_on(aid):
            raise AccountError("STOPPED", "꺼져 있어 봇이 팔 수 없습니다. 토스 앱에서 직접 파시거나, 실거래를 켠 뒤 다시 눌러 주세요.")

    def alive(self) -> bool:
        """옛 봇이 켜지면 안 되는 상태인지: 켜짐, 정리 중, 끝나지 않은 주문."""
        return self.store.exists() and (self._active() or bool(self.desk.orders))

    def wake(self) -> None:
        """설정을 바꿨거나 단추를 눌렀을 때 기다리지 않고 바로 한 바퀴 돕니다."""
        self._wake.set()

    def preflight(self) -> list[dict]:
        """켜기 전 점검. 토스에 여러 번 물으므로 몇 초 걸립니다."""
        if not self.store.exists():
            raise AccountError("NOT_FOUND", "실제 계좌가 없습니다. 먼저 만들어 주세요.")
        with self._run_lock:
            return live_preflight.run(self.store, self.client, self.data, self.desk, self._now)

    def start_account(self, aid: str = AID, acknowledge: bool = False) -> None:
        """점검 → 다른 봇 확인 → 저장 → 스레드. 어디서든 실패하면 꺼진 채로 둡니다."""
        with self._start_lock:
            self.ensure_mine()
            if self._is_on(aid):
                return
            stopped = self.store.run_state(aid).auto_stop
            if stopped and not acknowledge:
                raise AccountError("AUTO_STOPPED", "자동으로 멈춘 계좌입니다. 까닭을 확인한 뒤 다시 켜 주세요. " + str(stopped.get("text") or ""))
            stops, mark = self._stops, self.client.mark
            blocks = [i["text"] for i in self.preflight() if i["level"] == "block"]
            if blocks:
                raise AccountError("PREFLIGHT_BLOCKED", "아직 켤 수 없습니다. " + " ".join(blocks))
            same, owner = self.store.owner(self.client, self.desk.sent_with)
            ok, why = live_lease.acquire("new")
            if not ok:
                self._elsewhere = why == live_lease.OTHER_PROCESS
                self.ensure_mine()
                raise AccountError("LEGACY_RUNNING", why)
            if self._auto_thread:           # 켜짐을 저장하기 전에. 뒤에 켜면 그 사이에 화면이 읽고 '스레드가 죽었다'며 멈춥니다(check_thread)
                self.start_thread()
            started = False
            try:
                with self.store.lock(aid):
                    if self._stops != stops:
                        raise AccountError("STOPPED", "점검하는 사이에 '봇 끄기'를 눌러 켜지 않았습니다.")
                    if same == WAIT or self.client.mark != mark or same != MINE and (self.store.book(aid).state.positions or self.desk.orders):
                        raise AccountError("PREFLIGHT_BLOCKED", "점검하는 사이에 토스 키가 바뀌어 켜지 않았습니다. 다시 점검해 주세요.")
                    if owner is not None:
                        self._claim(owner)
                    self.store.start(aid, acknowledge)
                    try:
                        self._prepare_start(aid, stopped)
                    except Exception:
                        if not self.store.set_run_state(aid, running=False):
                            self._dead.add(aid)
                        raise
                    self._closing = False
                    self._dead.discard(aid)
                    started = True
            finally:
                live_lease.finish("new", started)
            self.events.add("START", "실거래를 켰습니다.", aid)
        self.wake()

    def _claim(self, owner: dict) -> None:
        try:
            self.store.claim(owner)
        except (OSError, ValueError):
            raise AccountError("SAVE_FAILED", "상태를 저장하지 못해 켜지 않았습니다. 저장 공간을 확인해 주세요.") from None

    def _prepare_start(self, aid: str, stopped: dict | None) -> None:
        cfg, book, now = self.store.get_config(aid), self.store.book(aid), self._now()
        self.store.sync_budget(cfg.real_limits.budget_total, self.desk.committed())
        book = self.store.book(aid)
        book.memo.update(on_at=int(now), force=True, exits={})     # 꺼지기 전에 정한 매도는 지금 가격으로 다시 판단합니다
        if book.state.day and (book.state.day_halted or stopped and stopped.get("code") == "DAILY_LOSS"):
            # 하루 손실로 멈춘 것을 보고 다시 켰으므로 지금 평가액부터 오늘의 손실을 새로 셉니다(멈춘 뒤 끄기를 눌러 기록을 지웠어도)
            book.state.day_start_equity, book.state.day_halted = round(equity_of(book.state), 6), False
        for memory in (self._told, self._refused, self._tries, self._short, self._hurry):
            memory.clear()
        self._held, self._held_at = None, -math.inf                 # 꺼져 있는 동안 토스 계좌가 바뀌었을 수 있습니다
        try:
            self.store.save_state(aid)
        except (OSError, ValueError):
            raise AccountError("SAVE_FAILED", "상태를 저장하지 못해 켜지 않았습니다. 저장 공간을 확인해 주세요.") from None

    def restore(self) -> None:
        """서버가 뜰 때 한 번. 켜져 있었으면 이어서 돌고, 꺼져 있어도 끝나지 않은 주문이 있으면 확인을 끝냅니다."""
        if not self.store.exists():
            with self._thread_lock:
                self._auto_thread = True
            return
        run = self.store.run_state(AID)
        if self._is_on(AID):
            ok, why = live_lease.acquire("new", restoring=True)
            live_lease.finish("new", ok)
            if why == live_lease.OTHER_PROCESS:     # 저장 파일과 걸린 주문은 돌고 있는 쪽의 것이라 건드리지 않습니다
                self._elsewhere = True
                self._dead.add(AID)
                return self._alert("OTHER_PROCESS", why)
            if not ok:
                self._auto_stop(AID, "LEGACY_RUNNING", why)
        elif run.auto_stop:
            try:
                left = list(self.store.book(AID).state.positions)
            except AccountError:
                left = []
            if left:
                self._alert("LEFT_AFTER_STOP", f"자동으로 멈춘 상태에서 서버가 다시 켜졌습니다. 봇이 산 종목이 남아 있고 손절도 멈춰 있습니다"
                                               f"({', '.join(map(self._called, left))}). 화면에서 확인해 주세요.")
        try:
            with self.store.lock(AID):
                self.store.book(AID)
                self.desk.load()
        except AccountError as e:
            self._alert("CORRUPT", str(e))
        if self._is_on(AID) or self.desk.orders:
            self.start_thread()
        else:
            with self._thread_lock:
                self._auto_thread = True

    def stop_info(self) -> dict:
        """끄기 전에 사용자에게 보여 줄 것: 남는 종목과 문장."""
        with self.store.lock(AID):
            try:
                held = [{"symbol": s, "qty": p.qty} for s, p in self.store.book(AID).state.positions.items()]
            except AccountError:
                held = []
        text = ("걸린 주문을 취소하고 매매를 멈춥니다." if not held else
                f"봇이 산 종목 {len(held)}개가 그대로 남고, 손절도 멈춥니다. 다 팔고 끄려면 '모두 팔고 멈추기'를 눌러 주세요.")
        return {"holdings": held, "text": text}

    def stop_account(self, aid: str = AID) -> None:
        """끕니다. 걸린 주문의 취소는 실행기가 이어서 확인합니다. 가진 종목은 그대로 두며 손절도 멈춥니다."""
        self.ensure_mine()
        with self.store.lock(aid):
            was_on = self.store.run_state(aid).running or self._closing
            self._stops += 1                    # 켜기 전 점검이 몇 초 걸립니다. 그 사이에 껐으면 켜지 않습니다
            self._closing = False
            if not self.store.set_run_state(aid, running=False, auto_stop=None, sell_now=(), stop_when_flat=False):
                self._dead.add(aid)
                self.wake()
                raise AccountError("SAVE_FAILED", "매매를 멈췄지만 저장하지 못했습니다. 저장 공간을 확인한 뒤 다시 꺼 주세요. "
                                                  "그대로 서버가 다시 켜지면 실거래도 켜질 수 있습니다.")
            if aid in self._rt:
                self._rt[aid].show(None)
            try:
                memo, left = self.store.book(aid).memo, list(self.store.book(aid).state.positions)
                memo["exits"], self._dirty = {}, True
            except AccountError:
                left = []
        if was_on:
            self.events.live(aid, self._title(), "STOP", "실거래를 껐습니다." + (
                f" 봇이 산 종목이 남아 있고 손절도 멈췄습니다({', '.join(map(self._called, left))})." if left else ""), None, "warn" if left else "info")
        self.wake()

    def pause_buy(self, aid: str, on: bool) -> None:
        self.ensure_mine()
        super().pause_buy(aid, on)
        self.wake()

    def sell(self, aid: str, symbol: str) -> None:
        """봇이 산 만큼을 지금 가격에 팝니다. 장이 닫혀 있으면 다음 장이 열릴 때 팝니다."""
        super().sell(aid, symbol)
        self.wake()

    def sell_all_stop(self, aid: str = AID) -> None:
        with self.store.lock(aid):
            self._need_on(aid)
            held = tuple(self.store.book(aid).state.positions)
            if held or self.desk.orders:            # 걸린 매수가 뒤늦게 체결될 수 있어 끝까지 확인한 뒤 끕니다
                self._save_run(aid, sell_now=held, stop_when_flat=True)
            else:
                self.stop_account(aid)
        self.wake()

    def resolve(self, local_id: str, is_bot_order: bool, order_id: str | None = None) -> None:
        """확인하지 못한 주문에 대한 사용자의 대답."""
        self.ensure_mine()
        self.desk.resolve(local_id, is_bot_order, order_id)
        self.events.add("RESOLVED", "확인하지 못한 주문을 " + ("봇이 낸 주문으로" if is_bot_order else "직접 낸 주문으로") + " 정했습니다.", AID)
        if self._auto_thread:
            self.start_thread()
        self.wake()

    def settle(self, local_id: str) -> None:
        """토스의 답이 봇의 기록과 맞지 않는 주문을, 사용자가 토스 앱에서 끝난 것을 확인하고 눌렀을 때 끝냅니다."""
        self.ensure_mine()
        with self._run_lock:
            self._need_account()
            self.desk.settle(local_id)
        self.events.add("RESOLVED", "토스의 답이 맞지 않던 주문을 끝난 것으로 정했습니다.", AID)
        self.wake()

    def match_holdings(self, symbol: str) -> None:
        """수량이 맞지 않아 잠긴 종목의 기록을 토스 계좌의 수량에 맞춥니다. 사용자가 확인하고 눌렀을 때만 부릅니다."""
        self.ensure_mine()
        with self._run_lock:
            with self.store.lock(AID):
                book = self.store.book(AID)
                if symbol not in book.state.positions or book.memo.get("locks", {}).get(symbol) != "MISMATCH":
                    raise AccountError("RESOLVED", "이미 맞춘 종목입니다.")
            self._need_account()
            self._clear_orders(symbol)
            held = read_holdings(self.account)
            if held is None:
                raise AccountError("BUSY", "토스 계좌의 수량을 확인하지 못했습니다. 잠시 뒤 다시 해 주세요.")
            with self.store.lock(AID):
                pos = self.store.book(AID).state.positions.get(symbol)
                if pos is None:                     # 취소하는 사이 다 팔렸음
                    return self._unlock(symbol, "MISMATCH")
                have = held.get(_name(self.store.meta(AID).market, symbol), 0.0)
                if have < pos.qty and not self._save(self._adjust, symbol, pos.qty - math.floor(have)):
                    raise AccountError("SAVE_FAILED", "저장하지 못했습니다. 저장 공간을 확인해 주세요.")
                self._unlock(symbol, "MISMATCH")
        self.wake()

    def take_over(self, symbol: str) -> None:
        """봇이 산 종목을 봇의 기록에서 뺍니다. 토스 계좌의 주식은 그대로 있고, 그 뒤로는 사용자가 직접 관리합니다."""
        self.ensure_mine()
        with self._run_lock:
            if symbol not in self.store.book(AID).state.positions:
                raise AccountError("NOT_FOUND", "봇이 가지고 있지 않은 종목입니다.")
            self._clear_orders(symbol)
            with self.store.lock(AID):
                book = self.store.book(AID)
                pos = book.state.positions.get(symbol)
                if pos is None:                     # 취소하는 사이 다 팔렸음
                    raise AccountError("NOT_FOUND", "그사이 다 팔려서 뺄 것이 없습니다.")
                if not self._save(self._adjust, symbol, pos.qty, "직접 관리하시도록 봇의 기록에서 뺐습니다."):
                    raise AccountError("SAVE_FAILED", "저장하지 못했습니다. 저장 공간을 확인해 주세요.")
                book.memo.setdefault("locks", {}).pop(symbol, None)
                book.memo.setdefault("exits", {}).pop(symbol, None)
                self._held_at = min(self._held_at, self._now() - HOLDINGS_SEC)      # 다음 바퀴에 보유를 다시 읽어 직접 가진 수량으로 보여 줍니다
        self.events.live(AID, self._title(), "TAKEN_OVER", f"{self._called(symbol)} {pos.qty:g}주를 봇에서 뺐습니다. 이제 봇이 이 주식을 팔지 않으며 손절도 하지 않습니다.",
                         symbol, "info")
        self.wake()

    def _clear_orders(self, symbol: str) -> None:
        """이 종목에 걸린 봇의 주문을 취소하고 끝난 것까지 확인합니다. 확인하지 못하면 BUSY."""
        if symbol in self.desk.unsure_symbols():
            raise AccountError("BUSY", "이 종목에 확인 중인 주문이 있습니다. 그 주문을 먼저 정리한 뒤 다시 눌러 주세요.")
        try:
            cfg = self.store.get_config(AID)
        except AccountError:
            cfg = None
        self._ready_desk(self.store.meta(AID).market, cfg)      # 서버가 막 켜져 아직 한 바퀴도 돌지 않았을 수 있음
        if self.desk.of(symbol):
            self._need_account()
        if self.desk.of(symbol) and not (self._save(self.desk.cancel, self.desk.of(symbol)) and not self.desk.of(symbol)):
            raise AccountError("BUSY", "이 종목에 걸린 주문을 취소하고 있습니다. 잠시 뒤 다시 눌러 주세요.")

    # ================================================================ 어느 토스 계좌인지
    def _same_account(self, tell: bool = True) -> bool:
        """지금 연결된 토스 계좌가 봇이 매매하던 계좌인지. 키를 바꾼 뒤에만 토스에 묻습니다(그대로면 아무것도 묻지 않음).

        다르거나 모르면 그 계좌를 보고 기록을 고치지도, 주문하지도 않습니다. 새 계좌에 직접 사 두신 같은 종목을 봇이 자기가 산 것으로 알고
        팔 수 있기 때문입니다. tell: 확인하지 못하고 있는 것을 알릴지(장이 닫힌 때에는 알리지 않음).
        """
        keys = self.client.mark
        if keys and keys == self.account.keys:
            self._doubt = ""
            return True
        same, owner = self.store.owner(self.client, self.desk.sent_with)
        if same == WAIT:
            now, self._doubt = self._now(), CHECKING_ACCOUNT
            if tell and now - self._unseen.setdefault("토스 키", now) >= HOLDINGS_SEC:
                self._alert("ACCOUNT_CHECKING", CHECKING_ACCOUNT)
            return False
        self._doubt = ""
        self._unseen.pop("토스 키", None)
        if same != MINE:
            left = live_preflight.has_left(self.store, self.desk)
            code, why, todo = ("OTHER_ACCOUNT", "토스 키가 다른 계좌의 것으로 바뀌었습니다.", OTHER_TODO) if same == OTHER else (
                "ACCOUNT_UNKNOWN", "등록한 토스 키가 봇이 매매하던 계좌의 것인지 견줄 기록이 없습니다.", LOST_TODO)
            if self._active():
                self._closing = False
                self._auto_stop(AID, code, f"{why} {todo if left else '이 계좌로 매매하시려면 점검한 뒤 다시 켜 주세요.'}")
            elif tell or (code, None) not in self._told:                    # 밤에는 되풀이하지 않습니다
                self._alert(code, f"{why} 걸려 있던 주문이 끝났는지 확인하지 못합니다. {todo}")
            return False
        if owner is not None:
            self._save(self.store.claim, owner)         # 적지 못해도 같은 계좌인 것은 확인했습니다. 서버가 다시 켜지면 또 묻습니다
        self.account.keys = keys
        return True

    def leaves_account(self, target: str) -> bool:
        """토스 키와 계좌 순번을 target(TossCredentials.mark)으로 바꾸면 봇이 매매하던 계좌를 떠나는지. 봇의 기록이 남아 있는 동안에는 떠나면 안 됩니다.
        봇이 쓰던 것으로 되돌리거나, 지금 등록된 것이 이미 봇의 계좌가 아니면(봇이 멈춰 있음) 아닙니다. 토스가 확인해 주지 않으면 떠나는 것으로 봅니다."""
        keys = self.client.mark
        if keys and keys == self.account.keys:
            return True
        return not self.store.used(target, self.desk.sent_with) and self.store.owner(self.client, self.desk.sent_with)[0] in (MINE, WAIT)

    def _need_account(self) -> None:
        """토스 계좌를 보고 기록을 고치거나 주문을 취소하는 단추를 누르셨을 때 먼저 부릅니다."""
        if not self._same_account(False):
            raise AccountError("BUSY", "등록한 토스 키가 봇이 매매하던 계좌의 것인지 확인하지 못했습니다. 키를 확인한 뒤 다시 해 주세요.")

    def _auto_stop(self, aid: str, code: str, text: str) -> None:
        """멈춤을 저장하고 알립니다. 저장하지 못해도 멈춥니다. 걸린 주문은 다음 바퀴에 취소합니다."""
        saved = False
        try:
            saved = self.store.set_run_state(aid, running=False, auto_stop={"code": code, "text": text, "at": int(self._now())})
        finally:
            if not saved:
                self._dead.add(aid)
                logger.critical("[실거래] 멈춘 것을 저장하지 못했습니다")
            self.events.auto_stop(aid, self._title(), code, text, True, saved)

    def _halt(self, text: str) -> None:
        """하루 손실 한도: 먼저 멈춤을 저장하고, 가진 종목을 모두 팝니다. 사용자가 다시 켤 때까지 쉽니다."""
        with self.store.lock(AID):
            if self._closing or not self._is_on(AID):       # 판단하는 사이 사용자가 껐으면 가진 종목을 그대로 둡니다
                return
            self._closing = True
            self.store.book(AID).state.day_halted = True
            self._auto_stop(AID, "DAILY_LOSS", text)

    # ================================================================ 한 바퀴
    def run_once(self) -> dict:
        """{"busy": 5초 뒤 다시 돌아야 하는지}"""
        with self._run_lock:
            busy = False
            if self.store.exists() and not self._elsewhere:
                try:
                    busy = self._cycle(self._now())
                    self._off_error = False
                except Exception as e:  # noqa: BLE001
                    busy = self._broken(e)
            self.events.flush()
            return {"busy": bool(busy)}

    def _broken(self, error: BaseException) -> bool:
        if self._active():
            self._closing = False
            self._crash(AID, error)
        elif not self._off_error:
            logger.error(f"[실거래] 꺼진 뒤의 확인에서 오류가 났습니다({type(error).__name__})", exc_info=error)
        if self.desk.orders and not self._off_error:    # 장부를 못 읽어도 걸린 주문의 취소는 보냅니다
            self._alert("ORDERS_LEFT", "오류로 멈췄는데 걸려 있던 주문이 있습니다. 취소를 보내 보지만, 토스 앱에서 직접 확인해 주세요.")
            for order in list(self.desk.orders.values()):
                try:
                    if self._same_account(False):
                        self.desk._send_cancel(order)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[실거래] 취소를 보내지 못했습니다({type(e).__name__})")
        self._off_error = True
        return bool(self.desk.orders)

    def _cycle(self, now: float) -> bool:
        store, desk = self.store, self.desk
        self._disk_bad = False
        with store.lock(AID):
            book = store.book(AID)
            desk.load()
            while book.notes:
                self._alert("RECOVERED", book.notes.pop(0), level="warn")
            run, active = store.run_state(AID), self._active()
            market = store.meta(AID).market
            self._show_pending(book)
            idle = not active and not desk.orders and not desk.unsaved
            rt = self._rt.setdefault(AID, _Runtime({}))
            cfg, error = (None, None) if idle else self._config(AID, rt, book.state)
        if idle:                                    # 계좌 락을 푼 뒤에 자리표를 돌려줍니다(락 순서: 자리표 → 계좌)
            self._finish_off()
            return False
        self._ready_desk(market, cfg)
        day = self._feed.market_day(market, mt.local_date(market, now))
        c = _Now(now, cfg, error, run, day)
        if cfg is not None:
            c.flags = self._flags_now(c, book)

        near = day is not None and day.open_ts - BEFORE_OPEN_SEC <= now < day.close_ts + AFTER_CLOSE_SEC
        if not self._same_account(near):
            self._save(desk.flush)
            return near and self._active()
        if near or desk.orders or desk.unsaved:
            self._orders(c)
        else:                                       # 밤에는 토스에 묻지 않습니다(점검 시간의 알림도 없음)
            self._unseen.clear()
        if not self._active():
            return self._go_off(now)
        self._off_at = None
        if cfg is None:
            return bool(desk.orders)
        if self._is_on(AID) and error is None:
            self._save(store.sync_budget, cfg.real_limits.budget_total, desk.committed())
        if near:
            self._reconcile(c)
        busy = self._session(c)
        self._after(c)
        return busy or bool(desk.orders)

    def _ready_desk(self, market: str, cfg: AccountConfig | None) -> None:
        """주문을 확인하기 전에: 시장, 토스가 수수료를 아직 모를 때 쓸 어림값, 취소를 기다릴 수 있는 시간."""
        self.desk.market, self.desk.wait_left = market, 10.0
        self.desk.cost = cfg.cost if cfg is not None else Cost(**default_config("real", market)["cost"])

    def _config(self, aid: str, rt: _Runtime, state) -> tuple[AccountConfig | None, str | None]:
        """(설정, 틀린 까닭). 틀렸으면 새로 사지 않고, 마지막 정상 설정이나 산 가격 기준 3% 손절로 가진 종목을 지킵니다."""
        try:
            return self.store.get_config(aid), None
        except AccountError as e:
            if e.code != "INVALID":
                raise
            text = "; ".join(f.message for f in e.fields[:3]) or str(e)
        if self._active():
            self._alert("CONFIG_INVALID", f"설정에 틀린 값이 있어 새로 사지 않습니다. 가진 종목은 계속 지킵니다. {text}", level="warn")
        if rt.cfg is not None:
            return rt.cfg, text
        busy = dict.fromkeys([*state.positions, *(order.symbol for order in state.pending.values())])
        if not busy:
            return None, text
        raw = default_config("real", self.store.meta(aid).market)
        raw.update(id=aid, name=self._title(), symbols=[{"symbol": s, "name": ""} for s in busy])
        raw["real_limits"].update(budget_total=1, max_order_amount=1)       # 새로 사지 않으므로 쓰이지 않는 값
        raw["guards"]["stop_loss"]["params"].update(pct=3, overnight_pct=3)
        raw["guards"]["flatten"]["on"] = False
        cfg, errors = validate_config(raw)
        if errors:
            raise AccountError("CORRUPT", "설정을 읽을 수 없습니다.")
        return cfg, text

    def _flags_now(self, c: _Now, book: Book) -> RunFlags:
        """새로 사도 되는지까지 담은 표시. 장 시간을 토스에서 확인하지 못했거나 끝나기 10분 전이면 사지 않습니다."""
        flags = _flags(self._wanted(c.run), book.state, c.error)
        late = c.day is None or c.day.source != "toss" or not c.day.open_ts <= c.now < min(c.day.trade_end_ts, c.day.close_ts - BUY_END_SEC)
        return replace(flags, buy_paused=flags.buy_paused or late or self._closing)

    def _no_buy(self, c: _Now) -> bool:
        """새로 사면 안 되는지. 바퀴를 도는 사이에 누른 단추도 봅니다."""
        run = self.store.run_state(AID)
        return (c.flags.buy_paused or c.flags.config_error is not None or run.buy_paused or run.stop_when_flat
                or not self._is_on(AID))

    def _seen(self, what: str, ok: bool, now: float) -> None:
        """토스 계좌를 이어서 확인하지 못하면 알립니다. 가격을 볼 수 있으면 손절은 계속 해 봅니다."""
        if ok:
            self._unseen.pop(what, None)
        elif now - self._unseen.setdefault(what, now) >= HOLDINGS_OLD_SEC:
            self._alert("ACCOUNT_UNSEEN", f"토스 계좌의 {what}을 확인하지 못하고 있습니다. 확인될 때까지 새로 사지 않습니다. 체결 확인도 늦어질 수 있습니다.",
                        level="warn")

    def _show_pending(self, book: Book) -> None:
        """판단 엔진과 화면이 보는 '걸린 주문' = 토스에 낸 주문 + 가격을 기다리는 돌파 매수."""
        watches = {k: o for k, o in book.state.pending.items() if o.kind == "breakout" and k.startswith("w_")}
        book.state.pending = {**self.desk.pending(), **watches}

    # ---------------------------------------------------------------- 1. 주문 확인
    def _orders(self, c: _Now) -> None:
        desk = self.desk
        self._save(desk.flush)
        self._save(desk.refresh)
        self._seen("미체결 주문", desk.open_ok, c.now)

        def allowed(order: LiveOrder) -> bool:
            if c.cfg is None or c.day is None or not c.day.open_ts <= c.now < c.day.close_ts or not self._active():
                return False
            if order.keys != self.account.keys[:16]:        # 토스가 같은 주문인지 알아보는 범위가 키마다일 수 있습니다
                return False
            if order.side == "BUY":
                return not self._no_buy(c)
            pos = self.store.book(AID).state.positions.get(order.symbol)
            return pos is not None and order.qty <= pos.qty

        desk.resend(allowed)
        desk.search()
        late = [o for o in list(desk.orders.values()) if o.late and o.side == "BUY"]
        if late:                                    # 뒤늦게 확인된 매수는 이미 지난 판단이라 취소합니다
            self._save(desk.cancel, late)
        locks = self.store.book(AID).memo.setdefault("locks", {})
        if desk.open_ok:
            theirs = {o["symbol"] for o in desk.foreign}
            for symbol in [s for s, why in locks.items() if why == "USER_ORDER" and toss_name(desk.market, s) not in theirs]:
                self._unlock(symbol, "USER_ORDER")

    def _go_off(self, now: float) -> bool:
        """꺼진 뒤: 걸린 주문을 모두 취소하고 끝난 것을 확인합니다."""
        self._off_at = self._off_at or now
        self._save(self.desk.cancel, list(self.desk.orders.values()))
        with self.store.lock(AID):
            self.store.book(AID).state.pending = self.desk.pending()
        if self.desk.orders:
            if now - self._off_at >= OFF_WARN_SEC:
                self._alert("CANCEL_LEFT", "실거래를 껐지만 걸려 있던 주문이 취소됐는지 아직 확인하지 못했습니다. 토스 앱에서 확인해 주세요.")
            return True
        self._save(self.store.save_state, AID)
        self._finish_off()
        return False

    def _finish_off(self) -> None:
        if self._off_at is not None or self._dirty:
            self._off_at, self._dirty = None, False
            self._save(self.store.save_state, AID)
        live_lease.release("new")

    # ---------------------------------------------------------------- 2. 보유 맞추기
    def _reconcile(self, c: _Now) -> None:
        """토스 계좌의 보유를 1분마다 봅니다. 봇의 기록보다 적으면 직접 판 것인지 확인합니다.

        팔려는데 팔 수량이 모자라면 바퀴마다 봅니다. 직접 파신 줄 모르는 사이에 다시 사신 주식을 봇이 팔지 않게 하기 위함입니다.
        """
        if c.now - self._held_at < (HURRY_SEC if self._hurry else HOLDINGS_SEC):
            return
        held = read_holdings(self.account)
        self._seen("보유 종목", held is not None, c.now)
        if held is None:
            return
        if c.now - self._held_at > HOLDINGS_OLD_SEC:            # 오래 보지 못했으면 처음부터 다시 봅니다
            self._short.clear()
        self._held, self._held_at = held, c.now
        book = self.store.book(AID)
        locks, full = book.memo.setdefault("locks", {}), book.memo.setdefault("full", {})   # full: 토스에서 다 본 [산 때, 수량]
        for symbol in [s for s in full if s not in book.state.positions]:
            del full[symbol]
        for symbol in [s for s, why in locks.items() if why == "MISMATCH" and s not in book.state.positions]:
            self._unlock(symbol, "MISMATCH")                    # 잠긴 사이 걸려 있던 주문으로 다 팔렸음
        self._hurry.intersection_update(book.state.positions)
        for symbol, pos in list(book.state.positions.items()):
            name = _name(c.cfg.market, symbol)
            have = held.get(name, 0.0)
            if have >= pos.qty - 1e-9:
                last = book.state.last_exit.get(symbol)         # 방금 팔고 다시 샀으면 팔기 전의 보유가 늦게 보이는 것일 수 있음
                if full.get(symbol) != [pos.entry_ts, pos.qty] and (last is None or c.now - last.ts >= UNSEEN_SEC):
                    full[symbol], self._dirty = [pos.entry_ts, pos.qty], True
                self._short.pop(symbol, None)
                self._hurry.discard(symbol)
                self._unlock(symbol, "MISMATCH")
                continue
            # 이번에 산 뒤 한 번도 다 보지 못했으면 판 것이 아니라 조회가 늦는 것일 수 있습니다
            seen = full.get(symbol)
            known = seen is not None and seen[0] == pos.entry_ts and seen[1] >= pos.qty - 1e-9
            resting = self.desk.of(symbol)                      # 걸린 주문이 방금 체결된 것일 수도 있음
            if resting or not known:
                self._hurry.discard(symbol)                     # 더 오래 봐야 하는 때는 서두르지 않습니다
            if ((resting and not known) or any(o.sure_at < c.now for o in resting) or symbol in self.desk.unsure_symbols()
                    or locks.get(symbol) in ("SPLIT", "MISMATCH")):
                self._short.pop(symbol, None)
                self._hurry.discard(symbol)
                continue
            # 고칠 수량은 처음 본 때의 것입니다. 그 뒤에 봇이 판 것이나 직접 다시 사신 것을 섞지 않습니다
            since, first, qty = self._short.get(symbol, (0, 0, None))
            if qty != pos.qty:
                since, first, _ = self._short[symbol] = (c.now, pos.qty - math.floor(have + 1e-9), pos.qty)
            if c.now - since < (UNSEEN_SEC if resting or not known else HURRY_SEC if symbol in self._hurry else HOLDINGS_SEC):
                continue
            if resting:                                         # 줄어든 기록보다 많이 파는 주문이 남지 않게 먼저 취소합니다
                self._save(self.desk.cancel, resting)
                if self.desk.of(symbol) or symbol not in self._short:
                    continue                                    # 끝난 것을 확인하지 못했거나 그사이 체결됨
            sellable = read_sellable(self.account, name)
            if sellable is None or sellable >= pos.qty:
                continue
            check = book.memo.get("check") or {}
            prev, asked = check.get("prev", {}).get(symbol), symbol in check.get("done", ())
            today = c.day is not None and pos.entry_day == c.day.date
            if not known or (not today and not (asked and prev and abs(pos.last_price / prev - 1.0) <= HINT)):
                self._lock(symbol, "MISMATCH")      # 조회 지연이나 분할·병합 때문일 수도 있어 짐작하지 않습니다
            elif self._save(self._adjust, symbol, first):
                self._alert("SOLD_OUTSIDE", f"{symbol}: 토스 계좌에 봇의 기록보다 적게 있어, 직접 파신 것으로 보고 기록을 {pos.qty - first:g}주로 맞췄습니다.",
                            symbol, "warn")

    def _adjust(self, symbol: str, qty: float, reason: str = "토스 앱에서 직접 파신 것으로 보고 기록을 맞췄습니다.") -> None:
        """봇의 기록을 줄입니다. 화면에서 '팔기'를 누른 것처럼 그날은 다시 사지 않습니다."""
        with self.store.lock(AID):
            book = self.store.book(AID)
            pos = book.state.positions[symbol]
            self.store.record(AID, {"ts": int(self._now()), "type": "adjust", "symbol": symbol, "qty": qty, "price": pos.last_price,
                                    "reason_code": "USER_SELL", "reason": reason,
                                    "day": mt.local_date(self.store.meta(AID).market, self._now())})
            book.state, self._dirty = self.store.follow(book.state, book.ledger), True
            self._short.pop(symbol, None)

    def _lock(self, symbol: str, why: str) -> None:
        locks = self.store.book(AID).memo.setdefault("locks", {})
        if locks.get(symbol) != why:
            locks[symbol], self._dirty = why, True
            self._told.pop((f"LOCKED_{why}", symbol), None)
        self._alert(f"LOCKED_{why}", f"{symbol}: {LOCK_TEXT[why]} 그때까지 이 종목은 사고팔지 않습니다(손절도 멈춤).", symbol)

    def _unlock(self, symbol: str, why: str) -> None:
        locks = self.store.book(AID).memo.setdefault("locks", {})
        if locks.get(symbol) == why:
            del locks[symbol]
            self._dirty = True
            self.events.add("UNLOCKED", f"{self._called(symbol)}: 확인이 끝나 다시 매매합니다.", AID, data={"symbol": symbol})

    def _locked(self) -> set[str]:
        return self.desk.unsure_symbols() | set(self.store.book(AID).memo.get("locks", {}))

    # ---------------------------------------------------------------- 3. 장중
    def _session(self, c: _Now) -> bool:
        day, book = c.day, self.store.book(AID)
        if self.desk.orders and (day is None or not day.open_ts <= c.now < day.close_ts):
            # 정규장 밖에는 주문을 남기지 않습니다. 미국의 당일 주문은 애프터마켓이 끝날 때까지 살아 있습니다
            self._save(self.desk.cancel, list(self.desk.orders.values()))
        if day is None or c.now < day.open_ts + CLOSE_DELAY_SEC:
            return day is not None and c.now >= day.open_ts - 60
        memo = book.memo
        c.m = day.open_ts + math.floor((c.now - CLOSE_DELAY_SEC - day.open_ts) / 60) * 60
        if memo.get("day") != day.date:
            if c.now >= day.close_ts:
                return False
            self._new_day(c, book)
        elif memo.get("closed"):
            return False
        if c.now >= day.close_ts:
            return self._close(c, book)
        self._feed.new_day(day)

        before = memo.get("last_run")
        if before is not None and c.now - max(before, day.open_ts) > GAP_SEC:
            self._after_gap(c, book, before)
        memo["last_run"] = int(c.now)

        self._read_prices(c, book)
        self._splits(c, book)
        job = self._job(c, book)
        due = self._due(c, book)
        if book.state.day != day.date:
            self._feed.fetch_bars([job], c.now)
            job.need_bars = False
            with self.store.lock(AID):
                book.state = engine.begin_day(book.state, self._view(job, book, c.cfg, _boundary(c.cfg, day, min(c.m, day.trade_end_ts - 1))))
        self._watch(c, book)
        if self._no_buy(c):
            self._drop_buys(book)
        self._sell_out(c, book)
        if due and not self._closing and c.now < day.trade_end_ts:
            if job.need_bars:
                self._feed.fetch_bars([job], c.now)
            self._judge(c, book, job)
        if not self._closing:
            self._breakouts(c, book)
        rt = self._rt[AID]
        if c.error is None:
            rt.cfg, rt.warned = c.cfg, False
        rt.updated = int(c.now)
        return True

    def _new_day(self, c: _Now, book: Book) -> None:
        memo = book.memo
        prev = {**memo.get("marks", {}), **{s: pos.last_price for s, pos in book.state.positions.items()}}
        memo.update(day=c.day.date, end=c.day.trade_end_ts, closed=False, trades=[0, 0], stocks={}, exits={}, quiet=[], slot=(c.m - c.day.open_ts) // EQUITY_SEC,
                    check={"prev": prev, "since": memo.get("day") or "", "done": [], "asked": {}, "ones": {}})
        memo["force"] = c.now - c.day.open_ts > 60
        self._quotes.clear()
        self._tries.clear()
        self._refused.clear()
        self._dirty = True

    def _after_gap(self, c: _Now, book: Book, before: int) -> None:
        """꺼져 있던 사이에 상황이 달라졌으므로 걸어 둔 매수는 취소하고, 팔기로 했던 것은 지금 가격으로 다시 판단합니다."""
        start = max(before, c.day.open_ts)
        book.memo["gaps"] = [*book.memo.get("gaps", []), {"from": int(start), "to": int(c.now)}][-20:]
        minutes = round((c.now - start) / 60)
        if book.memo.get("on_at", 0) > before:      # 사용자가 꺼 두었던 것
            self.events.add("GAP", f"꺼져 있던 {minutes}분 동안에는 매매하지 않았습니다.", AID)
        else:
            self._alert("GAP", f"봇이 {minutes}분 동안 돌지 못했습니다. 그사이에는 매매도 손절도 하지 않았고, 이제 다시 봅니다.", level="warn")
        self._drop_buys(book)
        self._quotes.clear()
        self._tries.clear()
        book.memo.update(exits={}, force=True)

    def _drop_buys(self, book: Book) -> None:
        """걸린 매수를 모두 취소합니다. 확인은 다음 바퀴에도 이어서 합니다."""
        orders = [o for o in list(self.desk.orders.values()) if o.side == "BUY"]
        if orders:
            self._save(self.desk.cancel, orders)
        if any(o.side == "BUY" for o in book.state.pending.values()):
            self._dirty = True
            with self.store.lock(AID):
                book.state.pending = self.desk.pending()

    def _job(self, c: _Now, book: Book) -> _Job:
        state, rt = book.state, self._rt[AID]
        busy = [*state.positions, *(o.symbol for o in state.pending.values())]
        job = _Job(AID, c.cfg, c.error, c.run, c.day, c.m, list(dict.fromkeys([*(i.symbol for i in c.cfg.symbols), *busy])))
        job.specs = [(c.cfg.bar, engine.needed_bars(c.cfg, {p.method_id for p in state.positions.values()}))]
        job.index, job.need_bars = index_symbol(c.cfg), True
        job.minute_names, job.since = list(dict.fromkeys(busy)), max(c.day.open_ts, c.m - GAP_SEC)
        if job.minute_names and self._minute != c.m:
            self._feed.fetch_minutes([job])
            self._minute = c.m
        if rt.cfg is not None and rt.cfg is not c.cfg and not _same_rules(rt.cfg, c.cfg):
            book.memo["force"] = True
        return job

    def _due(self, c: _Now, book: Book) -> bool:
        return bool(book.memo.get("force") or self._again or book.state.day != c.day.date
                    or _boundary(c.cfg, c.day, c.m) > book.state.last_cycle_ts)

    # ---- 시세
    def _read_prices(self, c: _Now, book: Book) -> None:
        """가진 종목과 돌파를 기다리는 종목의 현재가. 받지 못한 것은 '움직이지 않음'이 아니라 '모름'입니다."""
        market, state, exits = c.cfg.market, book.state, book.memo.get("exits", {})
        names = list(dict.fromkeys([*state.positions, *(o.symbol for o in state.pending.values() if o.kind == "breakout")]))
        found = (self._feed._try(self.data.last_prices, [_name(market, s) for s in names]) or {}) if names else {}
        for symbol in [s for s in self._quotes if s not in names]:
            del self._quotes[symbol]
        self._traded = {s: at for s, at in self._traded.items() if s in state.positions}
        for symbol in names:
            quote = found.get(_name(market, symbol))
            rows, pos = self._quotes.get(symbol, []), state.positions.get(symbol)
            fresh = quote is not None and quote.price > 0 and quote.ts > 0 and c.now - quote.ts <= QUOTE_AGE_SEC
            if fresh and not (rows and c.now - rows[-1][0] < TICK_SEC - 2):     # 단추를 눌러 바로 돈 바퀴면 같은 가격을 두 번 세지 않습니다
                self._quotes[symbol] = [*rows, (c.now, float(quote.price))][-2:]
            bar, line = self._feed.last_minute(market, symbol, c.m), stop_line(c.cfg, pos) if pos is not None else None
            # 손절가 아래의 가격이 왔는데 오래된 체결이라 믿지 못하는 것도 '모름'입니다. 어제의 체결은 보지 않습니다
            stale = (quote is not None and not fresh and line is not None and 0 < quote.price <= line[0] and symbol not in exits
                     and (not quote.ts or quote.ts > c.day.open_ts))
            seen = (quote is not None and not stale) or (bar is not None and c.now - bar.t <= BAR_AGE_SEC)
            self._blind[symbol] = 0 if seen else self._blind.get(symbol, 0) + 1
            if self._blind[symbol] >= 3 and pos is not None:
                self._alert("BLIND", f"{symbol}: 토스 시세를 제때 받지 못해 손절을 확인하지 못하고 있습니다. 토스 앱에서 직접 확인해 주세요.", symbol)
            if not seen or pos is None:
                continue
            at = self._traded[symbol] = max(c.day.open_ts, quote.ts if quote is not None else 0, bar.t + 60 if bar is not None else 0)
            told = book.memo.setdefault("quiet", [])
            if c.now - at >= QUIET_SEC and symbol not in told and symbol not in exits:
                told.append(symbol)
                self._dirty = True
                self._alert("QUIET", f"{symbol}: {QUIET_SEC // 60}분 넘게 새 체결이 없습니다. 평소 거래가 잦은 종목이면 토스 시세가 멈춘 것일 수 있으니 "
                                     "토스 앱에서 확인해 주세요.", symbol, "warn")

    def _two(self, c: _Now, symbol: str) -> tuple[float, float] | None:
        """최근 두 번의 현재가 (낮은 쪽, 높은 쪽). 두 번을 다 보지 못했으면 None."""
        rows = [price for at, price in self._quotes.get(symbol, ()) if c.now - at <= QUOTE_AGE_SEC]
        return (min(rows), max(rows)) if len(rows) == 2 else None

    def _price(self, c: _Now, symbol: str) -> tuple[float, float] | None:
        """(최고가에 쓸 값, 손절에 쓸 값). 튄 가격 하나로 팔지 않도록 두 번 중 높은 쪽으로 손절을 봅니다."""
        two = self._two(c, symbol)
        if two is not None:
            return two
        bar = self._feed.last_minute(c.cfg.market, symbol, c.m)
        return (bar.c, bar.c) if bar is not None and c.now - bar.t <= BAR_AGE_SEC else None

    def _value(self, c: _Now, book: Book, symbol: str, bar_price: float | None) -> float | None:
        """가진 종목의 평가에 쓸 가격. None 이면 엔진이 마지막으로 본 가격(pos.last_price)을 씁니다.

        분할 직후에는 지난 봉이 옛 가격일 수 있어, 봉의 종가는 지금 가격에 더 가까울 때만 씁니다. 잠긴 종목의 가격은 바꾸지 않습니다.
        """
        if symbol in book.memo.get("locks", {}):
            return None
        price = self._price(c, symbol)
        if price is not None:
            return price[1]
        known, rows = book.state.positions[symbol].last_price, self._quotes.get(symbol)
        if bar_price is None or not known or abs(bar_price / known - 1.0) <= HINT:
            return bar_price
        return bar_price if rows and abs(bar_price - rows[-1][1]) < abs(known - rows[-1][1]) else None

    # ---- 액면분할
    def _splits(self, c: _Now, book: Book) -> None:
        """하루를 넘긴 종목은 날마다 분할이 있었는지 확인합니다. 모르는데 가격이 크게 다르면 그 종목을 잠급니다."""
        state, check, today = book.state, book.memo["check"], c.day.date
        held = [s for s, p in state.positions.items() if p.entry_day < today]
        sold = [i.symbol for i in c.cfg.symbols if i.symbol not in state.positions and i.symbol in state.last_exit
                and state.last_exit[i.symbol].day < today]
        for symbol in [s for s in [*held, *sold] if s not in check["done"]]:
            name, prev = _name(c.cfg.market, symbol), check["prev"].get(symbol)
            if c.now - check["asked"].get(symbol, -math.inf) >= ASK_SEC:
                dates = [*(self._days_between(check["since"], today) if check["since"] else []), today]
                found = [self._feed._try(self.data.price_adjustment, c.cfg.market, name, d) for d in dates]
                check["asked"][symbol], self._dirty = c.now, True
                ratio = next((r for r in found if self._is_split(r)), found[-1])
                if self._is_split(ratio):
                    self._apply_split(c, book, symbol, ratio)
                    continue
                if ratio is not None:
                    check["ones"].setdefault(symbol, c.now)
            rows = self._quotes.get(symbol)
            bar = self._feed.last_minute(c.cfg.market, symbol, c.m)
            price = rows[-1][1] if rows else bar.c if bar is not None else None
            moved = abs(price / prev - 1.0) if price and prev else None
            since = check["ones"].get(symbol)
            if since is not None and moved is not None and (moved <= JUMP or c.now - since >= TRUST_SEC):
                check["done"].append(symbol)
                self._dirty = True
                self._unlock(symbol, "SPLIT")
            elif symbol in held and moved is not None and moved > (HINT if since is None else JUMP):
                self._lock(symbol, "SPLIT")

    def _apply_split(self, c: _Now, book: Book, symbol: str, ratio: float) -> None:
        pos = book.state.positions.get(symbol)
        if pos is not None:                         # 계좌의 수량도 바뀐 것을 본 뒤에만 기록을 고칩니다
            held, qty_ratio = read_holdings(self.account), _split_ratios(ratio)[1]
            have = None if held is None else held.get(_name(c.cfg.market, symbol), 0.0)
            if have is None or have < math.floor(pos.qty * qty_ratio + 1e-6):
                return self._lock(symbol, "SPLIT")
        job = _Job(AID, c.cfg, c.error, c.run, c.day, c.m, [symbol])
        self._feed.forget(c.cfg.market, _name(c.cfg.market, symbol))
        with self.store.lock(AID):
            if self._save(self._split, job, book, symbol, ratio):
                book.memo["check"]["done"].append(symbol)
                self._unlock(symbol, "SPLIT")
                self._quotes.pop(symbol, None)
                self._dirty = True

    # ---- 손절 감시
    def _watch(self, c: _Now, book: Book) -> None:
        """판단 봉 사이에도 현재가로 하루 손실과 손절을 봅니다."""
        with self.store.lock(AID):
            state, marks, locks = book.state, book.memo.setdefault("marks", {}), book.memo.get("locks", {})
            prices = {}
            for symbol, pos in state.positions.items():
                price = self._price(c, symbol) if symbol not in locks else None
                if price is not None:
                    prices[symbol], pos.last_price, marks[symbol] = price[1], price[1], price[1]
                    pos.high_since_entry = max(pos.high_since_entry, price[0])
            if c.now >= c.day.trade_end_ts or self._closing:
                return
            base, equity, limit = state.day_start_equity, equity_of(state), c.cfg.limits.daily_loss_pct
            if base > 0 and state.positions and equity <= base * (1.0 - limit / 100.0):
                market = c.cfg.market
                return self._halt(engine.explain("DAILY_LOSS", limit=limit, base=engine.money(market, base), equity=engine.money(market, equity)))
            for symbol, price in prices.items():
                pos = state.positions[symbol]
                line = stop_line(c.cfg, pos)
                pos.stop_price, pos.stop_code = line or (None, None)
                if line is not None and price <= line[0]:
                    self._exit(book, symbol, line[1], engine.explain(line[1], price=engine.money(c.cfg.market, price),
                                                                      stop=engine.money(c.cfg.market, line[0])))

    # ---------------------------------------------------------------- 4. 나가야 하는 종목
    def _exit(self, book: Book, symbol: str, code: str, reason: str) -> None:
        exits = book.memo.setdefault("exits", {})
        if symbol not in exits:
            exits[symbol], self._dirty = {"code": code, "reason": reason}, True

    def _sell_out(self, c: _Now, book: Book) -> None:
        """나가기로 한 종목은 다 팔릴 때까지 바퀴마다 시장가로 팝니다. 주문 상한과 재주문 문턱을 따르지 않습니다."""
        state, exits = book.state, book.memo.setdefault("exits", {})
        if self._closing:
            text = (self.store.run_state(AID).auto_stop or {}).get("text") or "하루 손실 한도에 닿아 모두 팝니다."
            for symbol in state.positions:
                self._exit(book, symbol, "DAILY_LOSS", text)
        for symbol in c.flags.sell_now:
            if symbol in state.positions:
                self._exit(book, symbol, "USER_SELL", engine.explain("USER_SELL"))
        ready, others, locked = [], [], self._locked()
        for symbol in list(exits):
            orders = self.desk.of(symbol)
            if symbol not in state.positions and not orders:
                del exits[symbol]
                self._tries.pop(symbol, None)
                self._dirty = True
            elif symbol in locked:
                continue
            elif any(o.side == "SELL" and o.kind == "market" for o in orders):
                if self._stuck(symbol, c.now):
                    self._alert("SELL_SLOW", f"{symbol}: 지금 가격에 파는 주문이 아직 다 체결되지 않았습니다. 토스 앱에서 확인해 주세요.", symbol)
            else:
                ready.append(symbol)
                others += orders
        if others:
            self._save(self.desk.cancel, others)
        for symbol in ready:
            self._sell_market(c, book, symbol)

    def _stuck(self, symbol: str, now: float) -> bool:
        """지금 가격에 파는 주문을 냈는데 오래 체결되지 않는지(거래정지 등)."""
        return any(o.side == "SELL" and o.kind == "market" and now - o.ts >= SOLD_WARN_SEC for o in self.desk.of(symbol))

    def _sellable(self, c: _Now, symbol: str, pos) -> float | None:
        """지금 팔 수 있는 수량. 봇의 기록보다 적으면 계좌를 서둘러 확인하게 합니다."""
        found = read_sellable(self.account, _name(c.cfg.market, symbol))
        if found is not None and found < pos.qty:
            self._hurry.add(symbol)
        return found

    def _sell_market(self, c: _Now, book: Book, symbol: str) -> None:
        pos, tries, ex = book.state.positions.get(symbol), self._tries.get(symbol, [0, 0.0]), book.memo.get("exits", {}).get(symbol)
        if pos is None or ex is None or c.now < tries[1] or self.desk.of(symbol):
            return
        sellable = self._sellable(c, symbol, pos)
        qty = sell_piece(c.cfg.market, "market", min(pos.qty, pos.qty if sellable is None else sellable), pos.last_price)
        count, sent, why = tries[0] + 1, "", "토스 계좌에 팔 수 있는 수량이 없습니다."
        # 접수된 뒤에 거부될 수도 있으므로 횟수는 체결된 뒤에 지웁니다(_on_fill)
        self._tries[symbol] = [count, c.now + (EXIT_RETRY_SEC if count < EXIT_FAST_TRIES else EXIT_SLOW_SEC)]
        if qty >= 1:
            order = self._order(c, symbol, "SELL", "market", qty, None, pos.method_id, ex["code"], ex["reason"])
            sent = self._submit(c, book, order)
            why = _REJECT.get(order.code, "")
        if sent != "unknown" and (count > EXIT_FAST_TRIES or (count == EXIT_FAST_TRIES and sent != "ok")):
            self._alert("SELL_FAILED", " ".join(part for part in (
                f"{symbol}: 팔아야 하는데 팔리지 않습니다.", why, "1분마다 다시 해 봅니다. 급하면 토스 앱에서 직접 팔아 주세요.") if part), symbol)

    # ---------------------------------------------------------------- 5. 판단
    def _view(self, job: _Job, book: Book, cfg: AccountConfig, at: int) -> MarketView:
        """가상과 같은 재료에 실거래에서만 아는 것(현재가, 잠금, 직접 가진 종목, 매수 유의)을 더합니다."""
        view, now, market = super()._view(job, book, cfg, at), self._now(), cfg.market
        locked, stocks, c = self._locked(), book.memo.get("stocks", {}), _Now(now, cfg, None, None, job.day, m=job.m)

        def live(symbol: str, seen):
            name, code, mine = _name(market, symbol), seen.blocked_code, symbol in book.state.positions
            price = self._value(c, book, symbol, seen.last_price) if mine else seen.last_price
            if code is None and now - self.data.ok.get((market, name), -math.inf) > TICK_SEC * 6:
                code = "DATA_STALE"                 # 이번 판단에 쓸 봉을 받지 못함
            if not mine:
                if (stocks.get(symbol) or [None])[0] == "block":
                    code = "WARNING_STOCK"
                elif self._users(cfg, symbol):
                    code = "USER_HOLDING"
            if symbol in locked:
                code = "LOCKED"
            return replace(seen, last_price=price, blocked_code=code)

        return replace(view, symbols={s: live(s, seen) for s, seen in view.symbols.items()})

    def _users(self, cfg: AccountConfig, symbol: str) -> bool:
        """사용자가 직접 가진 종목이라 봇이 사지 않아야 하는지."""
        if cfg.real_limits is not None and cfg.real_limits.allow_shared_symbols:
            return False
        return (self._held or {}).get(_name(cfg.market, symbol), 0.0) > 0

    def _judge(self, c: _Now, book: Book, job: _Job) -> None:
        cfg, edge = c.cfg, _boundary(c.cfg, c.day, c.m)
        at = edge if edge > book.state.last_cycle_ts and c.now - edge <= 60 else int(c.now)
        with self.store.lock(AID):
            state = book.state
            view = self._view(job, book, cfg, at)
            decision = engine.decide(cfg, view, state, c.flags)
            book.memo["force"], self._again, self._dirty = False, False, True
            book.memo.setdefault("names", {}).update({i.symbol: i.name for i in cfg.symbols if i.name})
            state.last_cycle_ts = max(at, edge)
            self._why.clear()
            for row in decision.symbols:
                pos, seen = state.positions.get(row.symbol), view.symbols.get(row.symbol)
                if pos is not None:
                    pos.stop_price, pos.stop_code = row.stop_price, row.stop_code
                elif seen is not None and seen.last_price is not None:
                    book.memo.setdefault("marks", {})[row.symbol] = seen.last_price
            self._rt[AID].show(decision, at)
            if decision.halt is not None:
                self._halt(decision.account_reason)
        self._apply(c, book, () if self._closing else decision.intents, edge)

    def _apply(self, c: _Now, book: Book, intents, edge: int) -> None:
        """취소 → 시장가 매도 → 지정가 매도 → 매수."""
        for it in intents:
            if it.op in ("place", "replace") and it.side == "SELL" and it.kind == "market":
                self._exit(book, it.symbol, it.reason_code, it.reason)
        exits = book.memo.setdefault("exits", {})
        rest = [it for it in intents if it.symbol not in exits and it.op != "keep"]
        olds = {it.replaces for it in rest if it.op in ("cancel", "replace")}
        waiting = [self.desk.orders[k] for k in olds if k in self.desk.orders]
        if waiting:
            self._save(self.desk.cancel, waiting)
        with self.store.lock(AID):
            book.state.pending = {k: o for k, o in book.state.pending.items() if k not in olds}
        self._sell_out(c, book)
        for it in rest:
            if it.op == "cancel" or it.side != "SELL":
                continue
            pos = book.state.positions.get(it.symbol)
            if self.desk.of(it.symbol):
                self._again = True                  # 앞 주문이 끝난 것을 확인한 뒤 다시 판단합니다
            elif pos is not None and self._refused.get(it.symbol, (None,))[0] != edge:
                sellable = self._sellable(c, it.symbol, pos)
                qty = 0 if sellable is None else sell_piece(c.cfg.market, "limit", min(pos.qty, sellable), it.price)
                if qty >= 1:
                    order = self._order(c, it.symbol, "SELL", "limit", qty, it.price, pos.method_id, it.reason_code, it.reason)
                    if self._submit(c, book, order) == "rejected":
                        self._refuse(it.symbol, edge)
        for it in rest:
            if it.op == "cancel" or it.side != "BUY":
                continue
            if self.desk.of(it.symbol):
                self._again = True
            elif it.kind == "breakout":
                key = f"w_{edge}_{it.symbol}"
                with self.store.lock(AID):
                    book.state.pending[key] = PendingOrder(
                        key, it.symbol, "BUY", "breakout", it.price, it.trigger_base, it.trigger, it.qty, 0.0, int(c.now), it.method_id,
                        it.reason_code, it.reason, it.cap_pct, it.budget, it.stop_pct, it.method_stop)
            else:
                self._buy(c, book, it, it.price, edge)
        with self.store.lock(AID):
            self._show_pending(book)

    def _breakouts(self, c: _Now, book: Book) -> None:
        """돌파 매수는 가격이 기준에 닿을 때까지 주문을 내지 않고 지켜보다가, 닿으면 상한이 있는 지정가로 삽니다."""
        if self._no_buy(c):
            return
        for key, o in list(book.state.pending.items()):
            if not key.startswith("w_"):
                continue
            two, start = self._two(c, o.symbol), 0.0
            if o.trigger_base == "session_open":
                first = self._feed.opens.get((c.cfg.market, _name(c.cfg.market, o.symbol)))
                if first is None:
                    continue
                start = first[1]
            line = start + o.trigger
            if two is None or two[0] < line:
                continue
            price = o.price if o.price is not None else round_price(c.cfg.market, line * (1.0 + o.cap_pct / 100.0), "BUY")
            with self.store.lock(AID):
                book.state.pending.pop(key, None)
                self._dirty = True
            self._buy(c, book, o, price, _boundary(c.cfg, c.day, c.m))
            with self.store.lock(AID):
                self._show_pending(book)

    # ---------------------------------------------------------------- 6. 사기 직전의 마지막 확인
    def _buy(self, c: _Now, book: Book, want, price: float, edge: int) -> None:
        """want: 엔진의 Intent 또는 돌파를 기다리던 PendingOrder."""
        symbol = want.symbol
        why = self._cannot_buy(c, book, symbol, edge)
        qty = 0
        if why is None:
            qty, why = self._room(c, book, price, want)
        if why is not None:
            self._why[symbol] = why
            return
        order = self._order(c, symbol, "BUY", "limit", qty, price, want.method_id, want.reason_code, want.reason,
                            budget=fills.buy_cost(qty, price, c.cfg.cost), method_stop=want.method_stop, stop_pct=want.stop_pct,
                            plan_kind=want.kind, trigger_base=want.trigger_base, trigger=want.trigger, cap_pct=want.cap_pct,
                            decided_ts=int(c.now))
        sent = self._submit(c, book, order)
        if c.power is not None:
            c.power -= order.budget
        if sent == "ok":
            self._refused.pop(symbol, None)
        elif sent == "rejected":
            self._refuse(symbol, edge)
            self._why[symbol] = "토스가 주문을 받지 않았습니다. " + _REJECT.get(order.code, "")
            self._alert("BUY_REJECTED", f"{symbol} 매수 주문을 토스가 받지 않았습니다. {_REJECT.get(order.code, '')}".strip(), symbol, "warn")
        elif sent in ("not_sent", "not_saved"):
            self._why[symbol] = "주문을 보내지 못했습니다. 다음 판단에서 다시 봅니다."

    def _refuse(self, symbol: str, edge: int) -> None:
        self._refused[symbol] = (edge, self._refused.get(symbol, (0, 0))[1] + 1, self._now())

    def _cannot_buy(self, c: _Now, book: Book, symbol: str, edge: int) -> str | None:
        name = _name(c.cfg.market, symbol)
        if self._no_buy(c) or self._closing or c.cfg.real_limits is None:
            return "지금은 새로 사지 않습니다."
        if self._disk_bad or self.desk.unsaved:
            return "저장에 실패한 기록이 있어 새로 사지 않습니다."
        if symbol in book.state.positions or self.desk.of(symbol) or symbol in self._locked():
            return engine.explain("LOCKED") if symbol in self._locked() else "이미 샀거나 주문이 걸려 있습니다."
        refused = self._refused.get(symbol)
        if refused is not None and refused[0] == edge:
            return "방금 거절된 주문이라 다음 판단까지 기다립니다."
        if refused is not None and refused[1] >= REFUSED_MAX and c.now - refused[2] < REFUSED_REST_SEC:
            return f"토스가 이 종목의 주문을 {refused[1]}번 이어서 받지 않아 30분 쉽니다."
        if not self.desk.open_ok or self._held is None or c.now - self._held_at > HOLDINGS_OLD_SEC:
            return "토스 계좌의 주문과 보유를 확인하지 못해 사지 않습니다."
        if self._users(c.cfg, symbol):
            return engine.explain("USER_HOLDING")
        if any(o["symbol"] == name for o in self.desk.foreign):
            return "직접 낸 주문이 걸려 있는 종목이라 봇이 사지 않습니다."
        stocks = book.memo.setdefault("stocks", {})
        if symbol not in stocks:
            answer = live_preflight.stock_problem(self.client, c.cfg.market, symbol)
            if answer is None:
                return "매수 유의 종목인지 확인하지 못해 사지 않습니다."
            stocks[symbol], self._dirty = list(answer), True
        return engine.explain("WARNING_STOCK") if stocks[symbol][0] == "block" else None

    def _room(self, c: _Now, book: Book, price: float, want) -> tuple[int, str | None]:
        """한도 안에서 살 수 있는 수량. 접수됐는지 모르는 주문도 이미 산 것으로 셉니다."""
        cfg, state, committed = c.cfg, book.state, self.desk.committed()
        taken = set(state.positions) | {o.symbol for o in self.desk.orders.values()}
        if len(taken) >= cfg.limits.max_positions:
            return 0, f"자리 {cfg.limits.max_positions}개가 모두 찼습니다."
        if not c.asked_power:
            c.power, c.asked_power = read_buying_power(self.account, cfg.market), True
        if c.power is None:
            return 0, "토스에서 살 수 있는 돈을 확인하지 못해 사지 않습니다."
        spent = sum(p.qty * p.entry_price + p.cost_buy for p in state.positions.values())
        room = min(cfg.real_limits.budget_total - spent - committed, state.cash - committed, cfg.real_limits.max_order_amount,
                   MAX_ORDER_AMOUNT[cfg.market], c.power, want.budget)
        one = fills.buy_cost(1, price, cfg.cost)
        qty = min(int(want.qty), math.floor(room / one + 1e-9)) if room > 0 else 0
        return (qty, None) if qty >= 1 else (0, engine.explain("NO_CASH", price=engine.money(cfg.market, one)))

    def _order(self, c: _Now, symbol: str, side: str, kind: str, qty: float, price: float | None, method: str, code: str, reason: str,
               **extra) -> LiveOrder:
        return LiveOrder(new_id(), symbol, side, kind, float(int(qty)), price, int(self._now()), c.day.date, method, code, reason,
                         **{"plan_kind": kind, **extra})

    def _submit(self, c: _Now, book: Book, order: LiveOrder) -> str:
        """"ok" | "rejected" | "not_sent" | "unknown" | "not_saved"."""
        if not self._active() or (order.side == "BUY" and self._no_buy(c)):     # 토스에 묻는 사이 끄거나 멈춤을 눌렀음
            return "not_sent"
        sent: list[str] = []
        if not self._save(lambda: sent.append(self.desk.submit(order))):
            return "not_saved"
        self._dirty = True
        with self.store.lock(AID):
            book.state.order_times.append(int(self._now()))
        if sent[0] != "rejected":
            return sent[0]
        if order.code == "opposite-pending-order-exists":
            name, other = toss_name(self.desk.market, order.symbol), "SELL" if order.side == "BUY" else "BUY"
            self.desk.refresh_foreign()
            if any(o["symbol"] == name and o["side"] == other for o in self.desk.foreign):
                self._lock(order.symbol, "USER_ORDER")
        tick = number(order.hint.get("tickSize")) if isinstance(order.hint, dict) and order.hint.get("field") == "price" else None
        if tick and tick > 0 and order.kind == "limit" and not order.id.endswith("-t"):
            steps = order.price / tick              # 토스가 알려 준 가격 단위로 새 주문을 한 번만 더 냅니다
            price = round((math.floor(steps + 1e-9) if order.side == "BUY" else math.ceil(steps - 1e-9)) * tick, 4)
            if price > 0:
                again = replace(order, id=new_id() + "-t", price=price, ts=int(self._now()), body={}, order_id=None, tries=0, code="",
                                hint=None, done=False, status="")
                result = self._submit(c, book, again)
                order.code = again.code
                return result
        return "rejected"

    # ---------------------------------------------------------------- 7. 하루의 끝과 정리
    def _close(self, c: _Now, book: Book) -> bool:
        """정규장이 끝나면 걸린 주문이 끝난 것을 보고 하루를 마칩니다. 그래도 남은 주문은 하루를 마친 뒤에도 계속 취소합니다(_session)."""
        if self.desk.orders and c.now < c.day.close_ts + AFTER_CLOSE_SEC:
            return True
        with self.store.lock(AID):
            book.state.pending = self.desk.pending()
            left = list(book.state.positions)
            if left and (self._closing or book.memo.get("exits")):
                self._alert("LEFT_AT_CLOSE", f"팔아야 하는 종목이 장이 끝날 때까지 다 팔리지 않았습니다({', '.join(map(self._called, left))}). 다음 장이 열리면 다시 봅니다.")
            self._save(self.store.add_equity, AID, c.day.close_ts, None)
            book.memo["closed"], self._dirty = True, True
            pnl, pct = self._day_pnl(book.state)
            self.events.day_summary(c.cfg, c.day.date, pnl, pct, *book.memo["trades"], len(left))
        return False

    def _after(self, c: _Now) -> None:
        store = self.store
        with store.lock(AID):
            book, run = store.book(AID), store.run_state(AID)
            state, memo = book.state, book.memo
            self._show_pending(book)
            if c.day is not None and memo.get("day") == c.day.date and not memo.get("closed"):
                slot = (c.m - c.day.open_ts) // EQUITY_SEC
                if slot > memo["slot"]:
                    memo["slot"] = slot
                    self._save(store.add_equity, AID, int(c.now), None)
            flat = not state.positions and not self.desk.orders
            if self._closing and flat:
                self._closing, self._dirty = False, True
                self._alert("ALL_SOLD", "하루 손실 한도로 멈춘 뒤 가진 종목을 모두 팔았습니다.", level="warn")
            elif run.running and run.stop_when_flat and flat:
                if not store.set_run_state(AID, running=False, sell_now=(), stop_when_flat=False):
                    self._dead.add(AID)
                    self._disk_bad = True
                self._rt[AID].show(None)
                self.events.live(AID, self._title(), "STOP", "봇이 산 종목을 모두 팔고 실거래를 껐습니다.", None, "warn")
            elif any(s not in state.positions and not self.desk.of(s) for s in run.sell_now):
                store.set_run_state(AID, sell_now=tuple(s for s in run.sell_now if s in state.positions or self.desk.of(s)))
            if self._dirty or c.now - self._saved_at >= SAVE_SEC:
                if self._save(store.save_state, AID):
                    self._dirty, self._saved_at, self._cannot_save = False, c.now, False

    # ================================================================ 화면이 읽는 것
    def check_thread(self) -> None:
        """켜짐인데 스레드가 죽어 있으면 멈춘 것으로 저장하고 알립니다(ADR-0017)."""
        if self._auto_thread and self.store.exists() and self._active() and not self.thread_alive():
            self._closing = False
            self._stop_everyone()

    def snapshot(self, aid: str = AID) -> dict:
        """PaperHub.snapshot 의 칸 + 실거래에서만 있는 것.

        orders: 토스에 낸 주문들. state 가 "ask" 면 found 를 보여 주고 resolve 로 답을 받습니다.
        locks: {종목: 까닭 문장}.  protecting: 지금 손절이 되고 있는지와 까닭.  user_holdings: 목록의 종목 중 직접 가진 수량.
        closing: 하루 손실로 멈춘 뒤 파는 중.  draft: 아직 비어 있는 칸이 있어 켤 수 없는 설정.
        """
        self.check_thread()
        with self.store.lock(aid):
            out, orders = super().snapshot(aid), [public_order(o) for o in list(self.desk.orders.values())]
            config = out["config"]
            market = out["market"]
            locks = {o["symbol"]: LOCK_TEXT["ORDER"] for o in orders if o["state"] in ("ask", "odd", "checking")}
            try:
                book = self.store.book(aid)
                mine = {s: p.qty for s, p in book.state.positions.items()}
                locks.update({s: LOCK_TEXT[why] for s, why in book.memo.get("locks", {}).items()})
            except AccountError:
                mine = {}
            theirs = {}
            for item in config.get("symbols") or ():
                symbol = item["symbol"] if isinstance(item, dict) else item.symbol
                extra = (self._held or {}).get(_name(market, symbol), 0.0) - mine.get(symbol, 0.0)
                if extra > 1e-9:
                    theirs[symbol] = extra
            if out["decision"]:
                for row in out["decision"]["symbols"]:
                    if row["symbol"] in self._why and row["symbol"] not in mine and not self.desk.of(row["symbol"]):
                        row.update(status="waiting", reason=self._why[row["symbol"]])
            weak = {s: "시세를 제때 받지 못함" for s in mine if self._blind.get(s, 0) >= 3}
            weak.update({s: "팔리지 않음" for s in mine if self._tries.get(s, (0,))[0] >= EXIT_FAST_TRIES or self._stuck(s, self._now())})
            weak.update({s: "확인이 필요해 잠김" for s in mine if s in locks})
            if self._elsewhere:
                guard = (False, "다른 곳에서 실거래가 돌고 있어 이 서버는 손절을 하지 않습니다.")
            elif not self._active():
                guard = (False, "꺼져 있어 손절도 멈춰 있습니다." if mine else "꺼져 있습니다.")
            elif self._doubt:
                guard = (False, self._doubt)
            elif self._cannot_save or self.desk.unsaved:
                guard = (False, "저장 공간이 모자라거나 파일에 쓸 수 없어 손절 주문을 내지 못합니다. 저장 공간을 확인해 주세요.")
            elif out.get("day") is None or book.memo.get("closed") or book.memo.get("day") != out["day"]:
                guard = (True, "장이 열리면 손절을 봅니다.")
            elif weak:
                rest = " 나머지 종목은 계속 보고 있습니다." if len(weak) < len(mine) else ""
                guard = (False, ", ".join(f"{out['names'].get(s) or s}: {why}" for s, why in weak.items()) + "." + rest)
            elif self._now() >= book.memo.get("end", math.inf):         # 국내는 종가를 정하는 마지막 10분
                guard = (True, "장이 끝나는 시간이라 지금은 보지 않습니다. 다음 장이 열리면 다시 봅니다.")
            else:
                quiet = [out["names"].get(s) or s for s in mine if self._now() - self._traded.get(s, math.inf) > BAR_AGE_SEC]
                guard = (True, "5초마다 현재가로 손절을 보고 있습니다."
                         + (f" {', '.join(quiet)}: {BAR_AGE_SEC // 60}분 넘게 새 체결이 없습니다." if quiet else ""))
            stop = config.get("guards", {}).get("stop_loss", {})
            if guard[0] and mine and stop.get("on") is False:
                guard = (False, "손절이 꺼져 있습니다.")
            if self._elsewhere:
                out["reason"] = live_lease.OTHER_PROCESS
            out.update(orders=orders, locks=locks, user_holdings=theirs, closing=self._closing,
                       user_orders=[dict(o) for o in self.desk.foreign], protecting={"on": guard[0], "text": guard[1]},
                       draft=self._is_draft(aid))
            return out

    def _is_draft(self, aid: str) -> bool:
        try:
            self.store.get_config(aid)
            return False
        except AccountError as e:
            return e.code == "INVALID"

    # ================================================================ 스레드
    def stop_thread(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        super().stop_thread(timeout)

    def _loop(self) -> None:
        wait = 0.0
        try:
            while True:
                self._wake.wait(wait)
                self._wake.clear()
                if self._stop.is_set():
                    with self._thread_lock:
                        if self._stop.is_set():
                            self._thread = None
                            return
                wait = TICK_SEC if self.run_once()["busy"] else IDLE_SEC
        except BaseException as e:  # noqa: BLE001  스레드가 죽은 채 '켜짐'으로 남지 않게(ADR-0017)
            logger.critical(f"[실거래] 실행기가 오류로 멈췄습니다({type(e).__name__})", exc_info=e)
            self._stop_everyone()
            with self._thread_lock:
                self._thread = None

    def _stop_everyone(self) -> None:
        self._auto_stop(AID, "CRASH", "실거래 실행기가 오류로 멈춰 매매를 껐습니다. 가진 종목의 손절도 멈춘 상태이고, 걸린 주문이 남아 있을 수 있습니다. "
                                      "토스 앱에서 확인한 뒤 다시 켜 주세요.")
