"""가상 실행기 (설계 9.1장, ADR-0021). 켜진 가상 계좌를 스레드 하나가 매분 차례로 처리합니다. 매매 조건은 여기에 없습니다(engine 만).

한 바퀴(run_once)
  계좌마다 할 일 정하기(락) → 시세 받기(락 없음) → 새 거래일·끊김·분할 확인(락) → 분할 비율 묻기(락 없음) → 봉 처리와 판단(락)

판단과 체결의 순서는 기법 시험(lab/method_test)과 같습니다: begin_day → decide → accept → step_account → 장부.
- 어느 시각의 판단은 그 시각부터의 봉이 처음 도착했을 때 '그 시각 앞까지 마감된 봉'으로 확정합니다. 그래서 봉이 늦게 와도, 한꺼번에
  밀려도, 껐다 켜도 제때 온 것과 같은 거래가 나옵니다.
- 봉이 아직 오지 않은 지금 시각의 판단은 미리 계산해 화면에만 보여 줍니다(book.planned). 다음 봉이 오면 같은 계산을 다시 해 확정합니다.
- 설정과 팔기·멈춤 단추는 누른 뒤에 시작하는 봉부터 적용합니다. 이미 지난 봉의 가격으로 팔리지 않게 하기 위함입니다.
- 장부에 적은 뒤에만 상태를 바꿉니다. 적은 직후 꺼졌으면 같은 봉을 다시 계산해 장부와 맞춰 보고, 다르면 장부를 따릅니다.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from fractions import Fraction

import numpy as np

from core.trading import engine, fills, ledger
from core.trading import market_time as mt
from core.trading.accounts import AccountError, AccountStore, Book, equity_of, follow_ledger
from core.trading.config_schema import default_config, validate_config
from core.trading.indicators import SymbolCtx
from core.trading.lab.method_test import STALE_SEC, index_symbol
from core.trading.market_data import CLOSE_DELAY_SEC, get_market_data
from core.trading.methods.registry import METHODS
from core.trading.models import (BAR_SECONDS, STOP_CODES, AccountConfig, AccountState, Bar, Bars, MarketDay, MarketView,
                                 RunFlags, SymbolView, day_number)
from core.trading.notify import TradeEvents
from core.trading.toss_client import NORMAL

logger = logging.getLogger("vwap_bot")

GAP_SEC = 300               # 마지막 처리 뒤 이보다 오래 비었으면 그동안의 봉으로 체결하지 않습니다
CLOSE_WAIT_SEC = 180        # 장이 끝난 뒤 마지막 봉을 기다리는 시간
EQUITY_SEC = 1800
WORKERS = 4
SPARE_BARS = 10             # 판단은 다음 봉이 온 뒤에 확정합니다. 그사이 끝난 봉에 밀려 판단에 쓸 봉이 모자라지 않게 더 받습니다
CHART_BARS = 400
CURVE_FINE_SEC = 30 * 86_400
WAKE_SEC = 5                # 매분 이 초에 깹니다
SLOW_WARN_SEC, SLOW_STOP_SEC, SLOW_COUNT = 20, 45, 3
# 액면분할 확인
ASK_SEC = 330               # 다시 묻는 간격. market_data 가 답을 300초 기억하므로 그보다 조금 길게
TRUST_SEC = 600             # "분할 없음"이 이만큼 이어지면 실제로 그만큼 움직인 것으로 봅니다
JUMP, HINT, SPLIT_MIN = 0.4, 0.1, 0.01
MISSED_DAYS = 20            # 꺼져 있던 동안의 분할을 되짚는 거래일 수

_EMPTY = Bars(np.zeros(0, np.int64), *(np.zeros(0) for _ in range(5)), np.zeros(0, np.int32), "toss")


class _Diverged(Exception):
    """다시 계산한 체결이 장부에 적힌 것과 다름. 장부를 따릅니다."""


def _name(market: str, symbol: str) -> str:
    """시세 쪽의 종목 표기(BRK-B → BRK.B)."""
    return symbol.replace("-", ".") if market == "US" else symbol


def _span(start: float, end: float) -> str:
    """한국 시각 '12/23 23:30부터 12/24 00:40까지'. 같은 날이면 뒤의 날짜는 뺍니다."""
    a, b = (datetime.fromtimestamp(t, mt.KST) for t in (start, end))
    day = "" if a.date() == b.date() else f"{b.month}/{b.day} "
    return f"{a.month}/{a.day} {a:%H:%M}부터 {day}{b:%H:%M}까지"


def rows_of(bars: Bars) -> list[list]:
    """화면으로 보낼 모양: [[시작 시각, 시, 고, 저, 종, 거래량]]"""
    return [list(row) for row in zip(*(getattr(bars, k).tolist() for k in ("t", "o", "h", "l", "c", "v")))]


def _listed(config: dict) -> dict[str, str]:
    """설정의 종목 목록을 {코드: 이름}으로. 손으로 고쳐 모양이 깨진 설정에서도 읽을 수 있는 것만 꺼냅니다."""
    items = config.get("symbols")
    return {i["symbol"]: i["name"] if isinstance(i.get("name"), str) else "" for i in (items if isinstance(items, list) else [])
            if isinstance(i, dict) and isinstance(i.get("symbol"), str)}


def _split_ratios(ratio: float) -> tuple[float, float]:
    """(가격 비, 수량 비). 반올림된 종가로 낸 비라서 10대 1, 3대 2 같은 값에 아주 가까우면 그 값으로 봅니다."""
    big = max(ratio, 1.0 / ratio)
    near = Fraction(big).limit_denominator(4)
    if abs(float(near) / big - 1.0) <= 0.005:
        up, down = float(near), float(1 / near)
        return (down, up) if ratio < 1 else (up, down)
    return ratio, 1.0 / ratio


# ---------------------------------------------------------------- 시세 보관
class _Kept:
    """받아 둔 봉과 그 봉으로 계산한 지표. 봉이 그대로면 지표를 다시 계산하지 않습니다."""

    def __init__(self, bars: Bars, tag=None, filling: bool = False):
        self.bars, self.tag, self.filling = bars, tag, filling
        self.cache: dict = {}
        self.tried = -math.inf


class _Feed:
    """시세를 받아 보관합니다. 받지 못한 종목은 빠질 뿐이며 계좌를 멈추지 않습니다. 계좌 락을 잡고 부르지 않습니다(읽기는 됨)."""

    def __init__(self, data, tag: str = "[가상 계좌]"):
        self.data, self.tag = data, tag                     # tag: 로그 머리말
        self.date: dict[str, str] = {}
        self.minutes: dict[tuple, list[Bar]] = {}           # (시장, 종목) → 최근에 받은 1분봉
        self.opens: dict[tuple, tuple[int, float]] = {}     # (시장, 종목) → 오늘 첫 거래 봉의 (시각, 시가)
        self.bars: dict[tuple, _Kept] = {}                  # (시장, 종목, 판단 봉, 개수)
        self.daily: dict[tuple, _Kept] = {}                 # (시장, 종목, 개수)

    def _try(self, work, *args, **kwargs):
        try:
            return work(*args, **kwargs)
        except Exception as e:  # noqa: BLE001  시세 하나의 실패가 다른 종목과 계좌를 막지 않게
            logger.warning(f"{self.tag} 시세를 받지 못했습니다({type(e).__name__})")
            return None

    def _each(self, work, items: list) -> list:
        if len(items) <= 1:
            return [work(item) for item in items]
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            return list(pool.map(work, items))

    def market_day(self, market: str, date: str) -> MarketDay | None:
        try:
            return self.data.market_day(market, date)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"{self.tag} 장 운영 시간을 받지 못해 평소 시간으로 봅니다({type(e).__name__})")
            return mt.rule_day(market, date)

    def new_day(self, day: MarketDay) -> None:
        """거래일이 바뀌면 그 시장의 어제 것을 버립니다."""
        if self.date.get(day.market) != day.date:
            self.date[day.market] = day.date
            for table in (self.minutes, self.opens, self.bars, self.daily):
                for key in [k for k in table if k[0] == day.market]:
                    del table[key]

    def forget(self, market: str, symbol: str) -> None:
        for table in (self.bars, self.daily):
            for key in [k for k in table if k[:2] == (market, symbol)]:
                del table[key]

    # ---- 1분봉
    def fetch_minutes(self, jobs: list["_Job"]) -> None:
        wanted: dict[str, dict[str, int]] = {}
        for job in jobs:
            for symbol in job.minute_names:
                key = _name(job.market, symbol)
                since = job.since if (job.market, key) in self.opens else job.day.open_ts
                table = wanted.setdefault(job.market, {})
                table[key] = min(since, table.get(key, since))
        ends = {job.market: (job.day, job.m) for job in jobs}
        for market, table in wanted.items():
            day, m = ends[market]
            full = [s for s, since in table.items() if since <= day.open_ts]        # 오늘 첫 시가를 모르는 종목은 장 시작부터
            rest = [s for s in table if s not in full]
            for names, since in ((full, day.open_ts), (rest, min((table[s] for s in rest), default=0))):
                if names:
                    self._store_minutes(market, names, since, day, m)

    def _store_minutes(self, market: str, names: list[str], since: int, day: MarketDay, m: int) -> None:
        found = self._try(self.data.minute_bars, market, names, since, NORMAL)
        if found is None and len(names) > 1:
            found = {}
            for symbol in names:                    # 한 종목 때문에 나머지까지 놓치지 않게
                found.update(self._try(self.data.minute_bars, market, [symbol], since, NORMAL) or {})
        for symbol, bars in (found or {}).items():
            columns = (getattr(bars, k).tolist() for k in ("t", "o", "h", "l", "c", "v"))
            rows = {bar.t: bar for bar in map(Bar._make, zip(*columns))}            # 같은 봉이 두 번 와도 하나
            rows = [rows[t] for t in sorted(rows) if day.open_ts <= t < day.close_ts and t + 60 <= m]
            self.minutes[(market, symbol)] = rows
            first = next((bar for bar in rows if bar.v > 0), None)
            known = self.opens.get((market, symbol))
            if first is not None and (known is None or first.t < known[0]):
                self.opens[(market, symbol)] = (first.t, first.o)

    def last_minute(self, market: str, symbol: str, at: int) -> Bar | None:
        """at 까지 끝난 마지막 1분봉."""
        rows = self.minutes.get((market, _name(market, symbol))) or []
        i = bisect_right(rows, at - 60, key=lambda bar: bar.t)
        return rows[i - 1] if i else None

    # ---- 판단 봉과 일봉
    def fetch_bars(self, jobs: list["_Job"], now: float, only: set | None = None) -> None:
        bars, daily = {}, {}
        for job in jobs:
            for bar, (count, days) in job.specs:
                for symbol in job.names:
                    name = _name(job.market, symbol)
                    if only is not None and (job.market, name) not in only:
                        continue
                    key = (job.market, name, bar, count + SPARE_BARS)
                    kept = self.bars.get(key)
                    if job.need_bars or (kept is not None and kept.filling):
                        bars[key] = None
                    if job.need_bars:
                        daily[(job.market, name, days)] = job.day.date
                if job.index is not None and job.need_bars and only is None:
                    daily[(job.market, _name(job.market, job.index), days)] = job.day.date

        def one_bars(key):
            market, symbol, bar, count = key
            self._keep(self.bars, key, self._try(self.data.decision_bars, market, symbol, bar, count, max_fetch=2), None)

        def one_daily(key):
            kept = self.daily.get(key)
            if kept is not None and kept.tag == daily[key] and (len(kept.bars.t) or now - kept.tried < ASK_SEC):
                return
            got = self._try(self.data.daily_bars, *key)
            self._keep(self.daily, key, got, daily[key])
            if key in self.daily:
                self.daily[key].tried = now

        self._each(one_bars, list(bars))
        self._each(one_daily, list(daily))

    @staticmethod
    def _keep(table: dict, key: tuple, new: Bars | None, tag) -> None:
        if new is None:
            return
        old = table.get(key)
        if old is not None and len(old.bars.t) == len(new.t) and all(
                np.array_equal(getattr(old.bars, k), getattr(new, k)) for k in ("t", "o", "h", "l", "c", "v")):
            old.tag, old.filling = tag, False
            return
        # 지난 날이 앞쪽으로 더 채워지는 동안은 판단할 때가 아니어도 매 바퀴 이어서 받습니다
        grown = old is None or not len(old.bars.t) or (len(new.t) and new.t[0] < old.bars.t[0])
        table[key] = _Kept(new, tag, bool(grown) and len(new.t) < key[-1])

    def prior_closes(self, job: "_Job", symbol: str) -> list[float]:
        """오늘 앞의 마지막 가격들(일봉, 판단 봉). 분할이 늦게 반영됐는지 볼 때 씁니다."""
        name, today, out = _name(job.market, symbol), day_number(job.day.date), []
        bar, (count, days) = job.specs[-1]
        for kept in (self.daily.get((job.market, name, days)), self.bars.get((job.market, name, bar, count + SPARE_BARS))):
            if kept is not None:
                i = int(np.searchsorted(kept.bars.day, today))
                if i:
                    out.append(float(kept.bars.c[i - 1]))
        return out

    def chart_rows(self, market: str, name: str, bar: str) -> list[list]:
        """화면에서 차트를 열었는데 받아 둔 봉이 없을 때. 계좌 락을 잡지 않은 채 부릅니다."""
        if bar == "1d":
            found = self._try(self.data.daily_bars, market, name, CHART_BARS)
        else:
            found = self._try(self.data.decision_bars, market, name, bar, CHART_BARS)
        return rows_of(found) if found is not None else []

    def adjustments(self, asks: set[tuple[str, str, str]]) -> dict:
        items = sorted(asks)
        return dict(zip(items, self._each(lambda a: self._try(self.data.price_adjustment, *a), items)))


# ---------------------------------------------------------------- 한 바퀴 동안 쓰는 것
@dataclass
class _Job:
    aid: str
    cfg: AccountConfig
    error: str | None               # 설정이 틀려 새로 사지 않는 까닭
    run: object                     # 바퀴를 시작할 때의 RunState
    day: MarketDay
    m: int                          # 지금 분의 시작. 이 앞의 1분봉은 모두 끝났음
    names: list[str]                # 판단하고 체결할 종목
    minute_names: list[str] = field(default_factory=list)
    since: int = 0
    specs: list[tuple] = field(default_factory=list)        # [(판단 봉, (판단 봉 수, 일봉 수))]
    index: str | None = None
    need_bars: bool = False
    before: int | None = None       # 지난번에 처리한 분
    asks: dict = field(default_factory=dict)                # 종목 → 분할을 물을 거래일들
    jumps: dict = field(default_factory=dict)               # 분할인지 확인하지 못한 종목 → 40% 넘게 다른지

    @property
    def market(self) -> str:
        return self.cfg.market


class _Runtime:
    """계좌마다 메모리에만 두는 것."""

    def __init__(self, memo: dict):
        self.cfg: AccountConfig | None = None       # 지난 바퀴에 쓴 설정
        self.decision = None
        self.decision_dict: dict | None = None
        self.decided_at: int | None = None          # 그 판단의 시각(이 앞까지 마감된 봉을 봄)
        self.base = dict(memo.get("seen") or {})    # 이 실행기가 맡기 전에 처리한 마지막 봉
        self.seen: dict[str, set[int]] = {}         # 처리한 봉의 시각
        self.warned = False
        self.updated = 0

    def show(self, decision, at: int | None = None) -> None:
        self.decision, self.decision_dict, self.decided_at = decision, None, at


def _boundary(cfg: AccountConfig, day: MarketDay, t: int) -> int:
    """t 를 품은 판단 봉의 시작 시각 = 그때 해야 하는 판단의 시각."""
    seconds = BAR_SECONDS[cfg.bar]
    return day.open_ts + (t - day.open_ts) // seconds * seconds


def _flags(saved: dict, state: AccountState, error: str | None) -> RunFlags:
    """all: 모두 팔고 멈추는 중. 새로 사지 않고, 그사이 체결된 매수까지 모두 팝니다."""
    selling = bool(saved.get("all"))
    sell = set(state.positions) if selling else set(saved.get("sell_now") or ())
    return RunFlags(selling or bool(saved.get("buy_paused")), error, frozenset(sell))


def _urgent(state: AccountState, flags: RunFlags) -> bool:
    """판단 봉이 끝나기를 기다리지 않고 바로 판단할 일: 누른 팔기, 새로 사면 안 되는데(멈춤, 틀린 설정) 걸려 있는 매수 주문."""
    selling = {o.symbol for o in state.pending.values() if o.side == "SELL" and o.kind == "market"}
    no_buy = flags.buy_paused or flags.config_error is not None
    return (any(s in state.positions and s not in selling for s in flags.sell_now)
            or (no_buy and any(o.side == "BUY" for o in state.pending.values())))


def _same_rules(a: AccountConfig, b: AccountConfig) -> bool:
    """매매가 달라질 것이 없는 변경인지(이름, 알림)."""
    return a is b or replace(a, name=b.name, notify=b.notify, archived=b.archived, rev=b.rev) == b


class PaperHub:
    """가상 계좌 전부를 돌리는 실행기. 화면이 부르는 함수는 모두 잠금 안에서 짧게 끝납니다."""

    def __init__(self, store: AccountStore, data=None, notifier=None, now=time.time):
        """notifier: notify(key, message) 를 가진 객체(DiscordNotifier). None 이면 사건만 기록하고 알림은 보내지 않습니다."""
        self.store = store
        self.events = TradeEvents(store.root, notifier, now)
        self._now = now
        self._feed = _Feed(data if data is not None else get_market_data(), store.TAG)
        self._run_lock = threading.Lock()           # 한 바퀴는 한 번에 하나
        self._rt: dict[str, _Runtime] = {}
        self._dead: set[str] = set()                # 멈춘 것을 저장하지 못한 계좌. 이 프로세스에서는 다시 돌리지 않습니다
        self._slow = 0
        self._in_session = False
        self._thread_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._auto_thread = False                   # 계좌를 켤 때 스레드도 켤지(start_thread 를 부른 뒤부터)
        for aid in store.ids():                     # 화면 조회가 파일을 읽지 않도록 미리 읽어 둡니다
            try:
                store.meta(aid)
                store.book(aid)
            except AccountError as e:
                logger.error(f"{self.store.TAG} 계좌를 읽지 못했습니다({e.code})")

    # ================================================================ 켜기·끄기·팔기
    def _is_on(self, aid: str) -> bool:
        run = self.store.run_state(aid)
        return run.running and not run.auto_stop and aid not in self._dead

    def start_account(self, aid: str, acknowledge: bool = False) -> None:
        """켭니다. 상한을 넘거나 자동 정지 기록이 있으면 AccountError. acknowledge=True: 멈춘 까닭을 확인했다는 뜻."""
        if self._slow >= SLOW_COUNT and self._in_session and not self.store.run_state(aid).running:
            raise AccountError("BUSY", "지금 켜진 계좌를 처리하는 데 시간이 오래 걸려 장중에는 더 켤 수 없습니다. "
                                       "다른 계좌를 끄거나 장이 끝난 뒤 켜 주세요.")
        was_on = self._is_on(aid)
        if self._auto_thread:       # 켜짐을 저장하기 전에. 그 사이에 읽은 화면이 '실행기가 멈춰 있다'고 하지 않게
            self.start_thread()
        self.store.start(aid, acknowledge)
        with self.store.lock(aid):
            self._dead.discard(aid)
            if not was_on:
                self.store.book(aid).memo["on_at"] = int(self._now())
                try:
                    self.store.save_state(aid)
                except (OSError, ValueError) as e:  # 켜는 데는 지장이 없습니다. 다음 바퀴에 다시 저장합니다
                    logger.error(f"{self.store.TAG} {aid} 켠 때를 저장하지 못했습니다({type(e).__name__})")
                self.events.add("START", "계좌를 켰습니다.", aid)

    def _turn_off(self, aid: str) -> None:
        """걸린 주문을 취소하고 지난 판단을 화면에서 지웁니다. 다시 켜면 켠 뒤의 봉부터 씁니다(_resume)."""
        if aid in self._rt:
            self._rt[aid].show(None)
        book = self.store.book(aid)
        book.settle()
        if not book.missed and book.state.ledger_seq != book.ledger.seq:    # 장부에 적고 상태를 못 바꾼 채 멈춤
            book.state = follow_ledger(book.state, book.ledger)
        book.state, book.planned = replace(book.state.copy(), pending={}), None
        book.memo["force"] = True
        self.store.save_state(aid)

    def stop_account(self, aid: str) -> None:
        """끕니다. 걸린 주문은 취소하고, 가진 종목은 그대로 두며 손절도 멈춥니다. 자동 정지 기록과 누른 팔기는 지웁니다.

        '모두 팔고 멈추기'를 그만두는 방법이기도 합니다. 따로 눌러 둔 새로 사기 멈춤은 남습니다.
        """
        with self.store.lock(aid):
            was_on = self.store.run_state(aid).running
            if not self.store.set_run_state(aid, running=False, auto_stop=None, sell_now=(), stop_when_flat=False):
                self._dead.add(aid)
                raise AccountError("SAVE_FAILED", "계좌를 멈췄지만 저장하지 못했습니다. 저장 공간을 확인한 뒤 다시 꺼 주세요. "
                                                  "그대로 서버가 다시 켜지면 이 계좌도 켜질 수 있습니다.")
            if was_on:
                try:
                    self._turn_off(aid)
                except (AccountError, OSError, ValueError) as e:    # 켜짐 표시는 이미 껐으므로 멈춘 것은 맞습니다
                    logger.error(f"{self.store.TAG} {aid} 끄면서 상태를 저장하지 못했습니다({type(e).__name__})")
                self.events.add("STOP", "계좌를 껐습니다.", aid)

    def _save_run(self, aid: str, **changes) -> None:
        if not self.store.set_run_state(aid, **changes):
            raise AccountError("SAVE_FAILED", "저장하지 못했습니다. 저장 공간을 확인해 주세요.")

    def pause_buy(self, aid: str, on: bool) -> None:
        with self.store.lock(aid):
            run = self.store.run_state(aid)
            if run.stop_when_flat and not on:       # 다시 사면 산 것을 곧바로 되팝니다
                raise AccountError("BUSY", "가진 종목을 모두 파는 중이라 새로 살 수 없습니다. "
                                           "그만두려면 매매 멈추기를 눌러 주세요.")
            if run.buy_paused != bool(on):
                self._save_run(aid, buy_paused=bool(on))
                self.events.add("PAUSE_BUY" if on else "RESUME_BUY",
                                "새로 사기를 멈췄습니다." if on else "새로 사기를 다시 시작했습니다.", aid)

    def _need_on(self, aid: str) -> None:
        if not self._is_on(aid):
            raise AccountError("STOPPED", "꺼져 있는 계좌입니다. 켠 뒤에 팔 수 있습니다.")

    def sell(self, aid: str, symbol: str) -> None:
        """다음 1분봉의 시작 가격에 팝니다. 장이 닫혀 있으면 다음 거래일 첫 판단에서 팝니다."""
        with self.store.lock(aid):
            if symbol not in self.store.book(aid).view().positions:
                raise AccountError("NOT_FOUND", "이 계좌가 가지고 있지 않은 종목입니다.")
            self._need_on(aid)
            self._save_run(aid, sell_now=(*self.store.run_state(aid).sell_now, symbol))

    def sell_all_stop(self, aid: str) -> None:
        """새로 사지 않고(_flags), 가진 종목을 모두 판 뒤 끕니다."""
        with self.store.lock(aid):
            self._need_on(aid)
            held = tuple(self.store.book(aid).view().positions)
            if held:
                self._save_run(aid, sell_now=held, stop_when_flat=True)
            else:
                self.stop_account(aid)

    # ================================================================ 한 바퀴
    def run_once(self) -> dict:
        """켜진 계좌를 한 번 처리합니다. {"at", "elapsed_sec", "accounts": 처리한 수, "errors": {계좌: 까닭}}"""
        with self._run_lock:
            began, now = time.perf_counter(), self._now()
            errors: dict[str, str] = {}
            markets = {meta.market for meta in self.store.list() if meta.running}
            days = {market: self._feed.market_day(market, mt.local_date(market, now)) for market in sorted(markets)}
            jobs = self._guarded(self.store.ids(), errors, lambda aid: self._plan(aid, now, days))
            self._in_session = bool(jobs)
            if jobs:
                self._feed.fetch_minutes(jobs)
                self._feed.fetch_bars(jobs, now)
                jobs = self._guarded(jobs, errors, self._prepare)
                asks = {(job.market, _name(job.market, s), date) for job in jobs for s, dates in job.asks.items()
                        for date in dates}
                answers = self._feed.adjustments(asks) if asks else {}
                split = {key[:2] for key, ratio in answers.items() if self._is_split(ratio)}
                if split:                           # 분할이 반영된 봉으로 다시 받습니다
                    for key in split:
                        self._feed.forget(*key)
                    for job in jobs:
                        job.need_bars = True
                    self._feed.fetch_bars(jobs, now, only=split)
                jobs = self._guarded(jobs, errors, lambda job: self._work(job, answers))
            self.events.flush()
            elapsed = time.perf_counter() - began
            self._watch_speed(elapsed)
            return {"at": int(now), "elapsed_sec": round(elapsed, 4), "accounts": len(jobs), "errors": errors}

    def _guarded(self, items: list, errors: dict, work) -> list[_Job]:
        """계좌마다 따로 돌립니다. 한 계좌의 오류는 그 계좌만 멈춥니다."""
        done = []
        for item in items:
            aid = item if isinstance(item, str) else item.aid
            try:
                with self.store.lock(aid):
                    job = work(item) if self._is_on(aid) else None
            except Exception as e:  # noqa: BLE001
                if isinstance(e, AccountError) and e.code == "NOT_FOUND":
                    continue                        # 그사이 지워진 계좌
                errors[aid] = self._crash(aid, e)
                continue
            if job is not None:
                done.append(job)
        return done

    def _crash(self, aid: str, error: BaseException) -> str:
        """이 계좌만 자동 정지로 저장하고 알립니다. 스스로 다시 켜지 않습니다."""
        logger.error(f"{self.store.TAG} {aid} 처리 중 오류로 멈춥니다({type(error).__name__})", exc_info=error)
        if isinstance(error, AccountError):
            code, text = error.code, f"{error} 확인이 필요해 자동으로 멈췄습니다."
        else:
            code, text = "CRASH", "처리 중에 오류가 나 자동으로 멈췄습니다. 가진 종목의 손절도 멈춘 상태입니다. 확인한 뒤 다시 켜 주세요."
        self._auto_stop(aid, code, text)
        return text

    def _auto_stop(self, aid: str, code: str, text: str) -> None:
        try:
            with self.store.lock(aid):
                saved = self.store.set_run_state(aid, running=False,
                                                 auto_stop={"code": code, "text": text, "at": int(self._now())})
                if not saved:
                    self._dead.add(aid)
                    logger.critical(f"{self.store.TAG} {aid} 멈춘 것을 저장하지 못했습니다")
                try:
                    self._turn_off(aid)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"{self.store.TAG} {aid} 멈추면서 상태를 저장하지 못했습니다({type(e).__name__})")
                meta = self.store.meta(aid)
                cfg = self._rt[aid].cfg if aid in self._rt else None
                self.events.auto_stop(aid, meta.name, code, text, cfg is None or cfg.notify != "none", saved)
        except AccountError:                        # 그사이 지워짐
            pass

    def _watch_speed(self, elapsed: float) -> None:
        self._slow = self._slow + 1 if elapsed > SLOW_STOP_SEC else 0
        if elapsed > SLOW_WARN_SEC:
            self.events.add("SLOW", f"가상 계좌 한 바퀴를 처리하는 데 {elapsed:.0f}초가 걸렸습니다. 계속되면 켜 둔 계좌나 종목을 줄여 주세요.",
                            level="warn")

    # ---------------------------------------------------------------- 1. 할 일 정하기
    def _config(self, aid: str, rt: _Runtime, state: AccountState) -> tuple[AccountConfig | None, str | None]:
        """(설정, 틀린 까닭). 틀렸으면 마지막 정상 설정으로 산 종목을 지키고, 그것도 없으면 산 가격 기준 3% 손절만 합니다.

        산 종목이 없어도 걸린 주문이 있으면 그것을 취소할 때까지는 처리합니다.
        """
        try:
            return self.store.get_config(aid), None
        except AccountError as e:
            if e.code != "INVALID":
                raise
            text = "; ".join(f.message for f in e.fields[:3]) or str(e)
        if not rt.warned:
            rt.warned = True
            self.events.add("CONFIG_INVALID", f"설정에 틀린 값이 있어 새로 사지 않습니다. 가진 종목은 계속 지킵니다. {text}", aid, "warn")
        if rt.cfg is not None:
            return rt.cfg, text
        busy = dict.fromkeys([*state.positions, *(order.symbol for order in state.pending.values())])
        if not busy:
            return None, text
        meta = self.store.meta(aid)
        raw = default_config("paper", meta.market)
        raw.update(id=aid, name=meta.name, symbols=[{"symbol": s, "name": ""} for s in busy])
        raw["guards"]["stop_loss"]["params"].update(pct=3, overnight_pct=3)
        raw["guards"]["flatten"]["on"] = False
        cfg, errors = validate_config(raw)
        if errors:
            raise AccountError("CORRUPT", "설정을 읽을 수 없습니다.")
        return cfg, text

    def _plan(self, aid: str, now: float, days: dict) -> _Job | None:
        book = self.store.book(aid)
        while book.notes:
            self.events.add("RECOVERED", book.notes.pop(0), aid, "warn")
        rt = self._rt.setdefault(aid, _Runtime(book.memo))
        state, memo, run = book.state, book.memo, self.store.run_state(aid)
        cfg, error = self._config(aid, rt, state)
        if cfg is None:
            return None
        day = days.get(cfg.market)
        if day is None:
            return None
        m = day.open_ts + math.floor((now - CLOSE_DELAY_SEC - day.open_ts) / 60) * 60
        today = memo.get("day") == day.date
        if m < day.open_ts or (memo.get("closed") if today else m >= day.close_ts):
            return None
        self._feed.new_day(day)

        orders = [*state.pending.values(), *book.orders().values()]
        busy = list(dict.fromkeys([*state.positions, *(o.symbol for o in orders)]))
        listed = [item.symbol for item in cfg.symbols]
        old = [item.symbol for item in rt.cfg.symbols] if rt.cfg is not None else []
        names = list(dict.fromkeys([*listed, *old, *busy]))
        before = memo.get("last_run")
        job = _Job(aid, cfg, error, run, day, m, names, before=before)
        job.since = day.open_ts if not today or before is None else max(day.open_ts, before - GAP_SEC - 60)

        flags = _flags(self._wanted(run), state, error)
        due = (not today or m - (before or 0) > GAP_SEC or memo.get("force") or _urgent(state, flags)
               or cfg is not rt.cfg or before < _boundary(cfg, day, m))
        hold = book.hold
        priced = hold is not None and len(hold["prices"]) == len(hold["symbols"])
        everyone = due or not priced or m >= day.trade_end_ts
        job.minute_names = list(dict.fromkeys([*names, *(hold["symbols"] if hold else ())])) if everyone else busy
        open_question = state.last_cycle_ts < _boundary(cfg, day, min(m, day.trade_end_ts - 1))
        job.need_bars = bool(due or (open_question and busy))
        held = {pos.method_id for pos in state.positions.values()}
        for one in (rt.cfg, cfg):
            spec = (one.bar, engine.needed_bars(one, held)) if one is not None else None
            if spec is not None and spec not in job.specs:
                job.specs.append(spec)
        job.index = index_symbol(cfg)
        return job

    @staticmethod
    def _wanted(run) -> dict:
        return {"buy_paused": run.buy_paused, "sell_now": list(run.sell_now), "all": run.stop_when_flat}

    # ---------------------------------------------------------------- 2. 새 거래일, 끊김, 분할 확인
    def _prepare(self, job: _Job) -> _Job | None:
        book = self.store.book(job.aid)
        if book.memo.get("last_run") != job.before:
            return None                             # 시세를 받는 사이 '처음부터 다시' 등으로 바뀜. 다음 바퀴에
        self._resume(job, book)
        self._find_asks(job, book)
        return job

    def _resume(self, job: _Job, book: Book) -> None:
        """새 거래일을 열고, 꺼져 있던 구간이 있으면 걸린 주문을 취소하고 그 뒤의 봉부터 씁니다.

        서버가 5분 안에 다시 켜진 것은 이어서 돈 것으로 봅니다. 사용자가 껐다 켠 것은 짧아도 꺼 둔 동안의 봉을 쓰지 않습니다.
        """
        memo, day, m = book.memo, job.day, job.m
        before = job.before
        on_at = math.ceil(memo.get("on_at", m) / 60) * 60
        new_day = memo.get("day") != day.date
        seen = max(on_at if before is None else before, day.open_ts)    # 오늘 여기까지는 봤음
        start = max(seen, on_at)
        # 이제부터 볼 봉. 장이 끝날 때까지 다 보고 나서 꺼진 것은 놓친 구간이 없으므로 그대로 이어 갑니다
        begin = m if m - start > GAP_SEC and start < day.close_ts else start
        lost = begin > seen
        unfinished = new_day and before is not None and not memo.get("closed")      # 지난 거래일을 끝까지 보지 못함
        if unfinished and memo["close"] - before > GAP_SEC:
            self._note_gap(job, memo, before, memo["close"])
        if min(begin, day.close_ts) - seen > GAP_SEC:
            self._note_gap(job, memo, seen, min(begin, day.close_ts))
        if lost or new_day:
            book.settle()
        if lost or unfinished:
            count, book.planned = len(book.state.pending), None
            if count:
                book.state = replace(book.state.copy(), pending={})
                self.events.add("RESTART", f"꺼져 있어서 걸려 있던 주문 {count}개를 취소했습니다.", job.aid, "warn",
                                {"reason_code": "RESTART"})
        if new_day:
            prev = {**memo.get("marks", {}), **{s: pos.last_price for s, pos in book.state.positions.items()}}
            memo.update(check={"prev": prev, "since": memo.get("day"), "done": [], "ok": [], "past": [], "ones": {},
                               "asked": {}},
                        day=day.date, close=day.close_ts, closed=False, seen={}, trades=[0, 0])
        if new_day or lost:
            memo.update({"from": begin, "bar": begin - 60, "slot": (begin - day.open_ts) // EQUITY_SEC})
            memo["force"] = bool(memo.get("force")) or begin > day.open_ts

    def _note_gap(self, job: _Job, memo: dict, start: int, end: int) -> None:
        memo["gaps"] = [*memo.get("gaps", []), {"from": int(start), "to": int(end)}][-20:]
        self.events.add("GAP", f"{_span(start, end)}는 꺼져 있어 매매하지 않았습니다.", job.aid, "warn")

    @staticmethod
    def _is_split(ratio) -> bool:
        return ratio is not None and math.isfinite(ratio) and ratio > 0 and abs(ratio - 1.0) > SPLIT_MIN

    def _find_asks(self, job: _Job, book: Book) -> None:
        """분할을 물을 종목(job.asks)과, 확인될 때까지 시세를 믿지 않을 종목(job.jumps).

        가졌거나 판 적이 있는 종목은 전날과 10% 넘게 다르면 답을 받을 때까지, 나머지는 40% 넘게 다를 때 믿지 않습니다.
        """
        check, state, today = book.memo["check"], book.state, job.day.date
        kept = {s for s, pos in state.positions.items() if pos.entry_day < today}
        kept |= {s for s, last in state.last_exit.items() if last.day < today and s in job.names and s not in state.positions}
        for symbol in dict.fromkeys([*job.names, *(book.hold["symbols"] if book.hold else ())]):
            first = self._feed.opens.get((job.market, _name(job.market, symbol)))
            prev = check["prev"].get(symbol)

            def apart(price: float | None, limit: float) -> bool:
                return bool(first and price) and abs(first[1] / price - 1.0) > limit

            moved = apart(prev, HINT)
            if symbol not in check["ok"]:
                big = any(apart(p, JUMP) for p in (prev, *self._feed.prior_closes(job, symbol)))
                if big or (moved and symbol in kept and symbol not in check["done"]):     # 답을 받기 전에는 믿지 않음
                    job.jumps[symbol] = big
            dates = []
            asking = symbol in job.jumps or (symbol not in check["done"] and (symbol in kept or moved))
            if asking and job.m - check["asked"].get(symbol, -math.inf) >= ASK_SEC:
                dates = [today]
            if moved and check["since"] and symbol not in check["past"]:        # 며칠 꺼져 있던 동안의 분할
                check["past"].append(symbol)
                older = self._days_between(check["since"], today)
                dates = [*older, today] if older else dates
            if dates:
                job.asks[symbol] = dates

    @staticmethod
    def _days_between(first: str, last: str) -> list[str]:
        out, date = [], mt.shift(last, -1)
        while date > first and len(out) < MISSED_DAYS:
            if not mt.is_weekend(date):
                out.append(date)
            date = mt.shift(date, -1)
        return out[::-1]

    def _apply_answers(self, job: _Job, book: Book, answers: dict) -> None:
        check = book.memo["check"]
        for symbol, dates in job.asks.items():
            found = [answers.get((job.market, _name(job.market, symbol), date)) for date in dates]
            ratio = next((r for r in found if self._is_split(r)), found[-1])
            check["asked"][symbol] = job.m
            if self._is_split(ratio):
                self._split(job, book, symbol, ratio)
                check["done"].append(symbol)
                check["ok"].append(symbol)
                job.jumps.pop(symbol, None)
            elif ratio is not None and math.isfinite(ratio) and ratio > 0:
                since = check["ones"].setdefault(symbol, job.m)
                if symbol not in check["done"]:
                    check["done"].append(symbol)
                if job.jumps.get(symbol) and job.m - since >= TRUST_SEC:
                    check["ok"].append(symbol)              # 분할이 아니라 실제로 그만큼 움직인 것
                    job.jumps[symbol] = False
                if not job.jumps.get(symbol):
                    job.jumps.pop(symbol, None)
            else:
                check["ones"].pop(symbol, None)

    def _split(self, job: _Job, book: Book, symbol: str, ratio: float) -> None:
        """액면분할·병합: 장부에 적고 보유·판 가격·비교 기준을 새 가격으로 고칩니다."""
        price_ratio, qty_ratio = _split_ratios(ratio)
        today, ref, memo = job.day.date, f"split:{symbol}:{job.day.date}", book.memo
        book.settle()
        state = book.state
        pos, last = state.positions.get(symbol), state.last_exit.get(symbol)
        mine = (pos is not None or last is not None) and (pos is None or pos.entry_day < today) and (
            last is None or last.day < today)
        if mine:
            seen = self._feed.last_minute(job.market, symbol, job.m)
            price = seen.c if seen else (pos.last_price if pos else last.price) * price_ratio
            line = self.store.record(job.aid, {"ts": job.m, "type": "split", "symbol": symbol, "price_ratio": price_ratio,
                                               "qty_ratio": qty_ratio, "price": price, "day": today, "ref": ref})
            if line is not None:
                new = state.copy()
                if pos is not None:
                    after = ledger.split_position(pos, price_ratio, qty_ratio)[0]
                    if after is not None:
                        new.positions[symbol] = after
                    else:
                        del new.positions[symbol]
                new.last_exit = {**new.last_exit, **({symbol: replace(last, price=last.price * price_ratio)} if last else {})}
                if pos is not None and symbol not in new.positions:
                    new.last_exit[symbol] = book.ledger.last_exit[symbol]
                new.pending = {k: o for k, o in new.pending.items() if o.symbol != symbol}
                new.cash, new.ledger_seq = book.ledger.cash, book.ledger.seq
                book.state = new
                memo["force"] = True
                what = "액면분할" if price_ratio < 1 else "주식 병합"
                self.events.add("SPLIT", f"{symbol} {what}을 반영했습니다. 가격은 {price_ratio:g}배, 수량은 {qty_ratio:g}배가 됩니다.",
                                job.aid, data={"symbol": symbol, "price_ratio": price_ratio, "qty_ratio": qty_ratio})
        hold = book.hold
        if hold is not None and symbol in hold["prices"] and ref not in hold["splits"] and hold["at"] < job.day.open_ts:
            hold["prices"][symbol] *= price_ratio
            hold["splits"].append(ref)
            self.store.save_hold(job.aid)
        for table in (memo.setdefault("marks", {}), memo["check"]["prev"]):
            if symbol in table:
                table[symbol] *= price_ratio

    # ---------------------------------------------------------------- 3. 봉 처리와 판단
    def _work(self, job: _Job, answers: dict) -> _Job | None:
        book, rt = self.store.book(job.aid), self._rt[job.aid]
        memo = book.memo
        if memo.get("last_run") != job.before or memo.get("day") != job.day.date:
            return None
        self._apply_answers(job, book, answers)
        memo.setdefault("names", {}).update({i.symbol: i.name for i in job.cfg.symbols if i.name})  # 목록에서 뺀 뒤에도 이름으로 보이게
        old_cfg = rt.cfg or job.cfg
        old_flags = memo.get("flags") or self._wanted(job.run)
        try:
            self._replay(job, book, rt, old_cfg, old_flags)
            if book.missed:
                raise _Diverged
        except _Diverged:
            logger.warning(f"{self.store.TAG} {job.aid} 다시 계산한 체결이 장부와 달라 장부를 따릅니다")
            book.state, book.missed, book.planned = follow_ledger(book.state, book.ledger), [], None
            memo["force"] = True
        if memo.get("rev", job.cfg.rev) != job.cfg.rev and (rt.cfg is None or not _same_rules(rt.cfg, job.cfg)):
            memo["force"] = True                    # 바꾼 설정은 판단 봉이 끝나기를 기다리지 않고 바로 씁니다(뺀 종목의 매수 주문 취소)
        self._mark(job, book)
        self._foresee(job, book, rt)
        self._after(job, book)
        rt.cfg, rt.updated = job.cfg, job.m
        memo.update(last_run=job.m, flags=self._wanted(job.run), rev=job.cfg.rev)
        self.store.save_state(job.aid)
        return job

    def _replay(self, job: _Job, book: Book, rt: _Runtime, cfg: AccountConfig, saved: dict) -> None:
        """새로 온 1분봉을 시간 순서로 처리합니다. 봉을 처리하기 앞서 그 시각까지의 판단을 확정합니다."""
        memo, day = book.memo, job.day
        oldest = max(memo["from"], (job.before or 0) - GAP_SEC - 60)
        groups: dict[int, dict[str, Bar]] = {}
        late: list[tuple[int, str, Bar]] = []
        for symbol in job.names:
            seen, passed = rt.seen.setdefault(symbol, set()), memo["seen"].get(symbol, -1)
            for bar in self._feed.minutes.get((job.market, _name(job.market, symbol))) or []:
                if bar.t < oldest or bar.t in seen or bar.t <= rt.base.get(symbol, -1):
                    continue
                if bar.t < passed:
                    late.append((bar.t, symbol, bar))
                else:
                    groups.setdefault(bar.t, {})[symbol] = bar
            rt.seen[symbol] = {t for t in seen if t >= oldest - GAP_SEC}

        def passed_by(symbol: str, t: int) -> None:
            rt.seen[symbol].add(t)
            memo["seen"][symbol] = max(t, memo["seen"].get(symbol, -1))

        for t in sorted(groups):
            if memo["bar"] < t < day.trade_end_ts and any(bar.v > 0 for bar in groups[t].values()):
                for at in self._due(cfg, day, book, _flags(saved, book.state, job.error), t):
                    self._commit(job, book, rt, cfg, _flags(saved, book.state, job.error), at)
                memo["bar"] = t
            self._step(job, book, cfg, t, groups[t])
            for symbol in groups[t]:
                passed_by(symbol, t)
        for t, symbol, bar in sorted(late):
            self._step_late(job, book, rt, cfg, symbol, bar)
            passed_by(symbol, t)

    @staticmethod
    def _due(cfg: AccountConfig, day: MarketDay, book: Book, flags: RunFlags, t: int) -> list[int]:
        """시각 t 의 봉을 처리하기 앞서 해야 하는 판단의 시각들. 봉이 없던 시각의 판단은 건너뜁니다(기법 시험과 같음)."""
        state, at = book.state, _boundary(cfg, day, t)
        out = []
        if state.day != day.date and at > day.open_ts and book.memo["from"] <= day.open_ts:
            out.append(day.open_ts)                 # 장 시작의 판단은 봉이 없어도 합니다
        if book.memo.get("force") or _urgent(state, flags):
            return [*out, t]
        return [*out, at] if at > state.last_cycle_ts else out

    def _decide(self, job: _Job, book: Book, cfg: AccountConfig, flags: RunFlags, at: int):
        view = self._view(job, book, cfg, at)
        state = engine.begin_day(book.state, view)
        if state.day != book.state.day:             # 상태 파일을 잃고 장부에서 되살린 날에도 오늘 한 일을 기억합니다
            today = job.day.date
            state.stopped_today |= {s for s, x in state.last_exit.items() if x.day == today and x.reason_code in STOP_CODES}
            state.entered_today |= {(s, p.method_id) for s, p in state.positions.items() if p.entry_day == today}
            state.entered_today |= {(s, x.method_id) for s, x in state.last_exit.items() if x.day == today}
        decision = engine.decide(cfg, view, state, flags)
        return engine.accept(state, decision), decision

    def _commit(self, job: _Job, book: Book, rt: _Runtime, cfg: AccountConfig, flags: RunFlags, at: int) -> None:
        book.state, decision = self._decide(job, book, cfg, flags, at)
        book.memo["force"] = False
        rt.show(decision, at)

    def _view(self, job: _Job, book: Book, cfg: AccountConfig, at: int) -> MarketView:
        """시각 at 앞까지 마감된 봉. 자료 부족과 시세 끊김의 기준은 lab/method_test 의 _Feed.view 와 같습니다."""
        day, market, seconds = job.day, job.market, BAR_SECONDS[cfg.bar]
        count, days = engine.needed_bars(cfg, {pos.method_id for pos in book.state.positions.values()})
        number = day_number(day.date)

        def past_of(symbol: str) -> SymbolCtx:
            kept = self._feed.daily.get((market, _name(market, symbol), days)) or _Kept(_EMPTY)
            return SymbolCtx(kept.bars, int(np.searchsorted(kept.bars.day, number)) - 1, day, kept.cache)

        def view_of(symbol: str) -> SymbolView:
            kept = self._feed.bars.get((market, _name(market, symbol), cfg.bar, count + SPARE_BARS)) or _Kept(_EMPTY)
            last = int(np.searchsorted(kept.bars.t, at - seconds, side="right")) - 1
            ctx, past = SymbolCtx(kept.bars, last, day, kept.cache), past_of(symbol)
            start = int(kept.bars.t[last]) if last >= 0 else -1
            price, minute = ctx.c() if last >= 0 else past.c(), self._feed.last_minute(market, symbol, at)
            if minute is not None and minute.t >= start:
                price = minute.c
            if symbol in job.jumps:
                return SymbolView(ctx, past, None, "DATA_UNTRUSTED")
            if last < 0:
                return SymbolView(ctx, past, price, "DATA_SHORT")
            quiet = at - (start + seconds)
            stale = at - day.open_ts >= STALE_SEC and quiet > max(STALE_SEC, 3 * seconds)
            return SymbolView(ctx, past, price, "DATA_STALE" if stale else None)

        state = book.state
        names = dict.fromkeys([*(item.symbol for item in cfg.symbols), *state.positions,
                               *(o.symbol for o in state.pending.values())])
        index = index_symbol(cfg)
        return MarketView(at, day, {s: view_of(s) for s in names}, past_of(index) if index is not None else None)

    def _step(self, job: _Job, book: Book, cfg: AccountConfig, t: int, group: dict[str, Bar]) -> set[str]:
        """같은 시각의 봉들로 체결을 계산하고 장부에 적습니다. 체결된 종목을 돌려줍니다."""
        self._note_hold(job, book, group)
        bars = {s: bar for s, bar in group.items() if s not in job.jumps}
        if t >= job.day.trade_end_ts or not bars:
            return set()
        state = book.state
        waiting = {k: o for k, o in state.pending.items() if o.placed_ts > t}       # 이 봉보다 뒤에 낸 주문은 체결될 수 없음
        if waiting:
            state = replace(state.copy(), pending={k: o for k, o in state.pending.items() if k not in waiting})
        opens = {s: self._feed.opens[key][1] for s in bars if (key := (job.market, _name(job.market, s))) in self._feed.opens}
        new, done = fills.step_account(state, bars, job.day, opens, cfg.cost)
        for fill in done:
            self._write(job, book, cfg, fill)
        filled = {fill.symbol for fill in done}
        new.pending.update({k: o for k, o in waiting.items() if o.symbol not in filled})
        if not book.missed:
            new.cash, new.ledger_seq = book.ledger.cash, book.ledger.seq
        book.state = new
        return filled

    def _write(self, job: _Job, book: Book, cfg: AccountConfig, fill: fills.Fill) -> None:
        if book.missed:                             # 적은 직후 꺼졌던 체결: 장부에 이미 있습니다
            if fill.ref != book.missed[0]:
                raise _Diverged
            book.missed.pop(0)
        elif self.store.record(job.aid, ledger.fill_event(fill, job.day.date)) is None:
            raise _Diverged
        else:
            self.events.fill(cfg, fill, book.memo.get("names", {}).get(fill.symbol, ""))
        book.memo["trades"][fill.side == "SELL"] += 1

    def _step_late(self, job: _Job, book: Book, rt: _Runtime, cfg: AccountConfig, symbol: str, bar: Bar) -> None:
        """더 새 봉을 처리한 뒤에 늦게 온 봉. 그때 있던 주문과 보유에만 쓰고, 체결됐으면 그 뒤의 봉으로 손절을 다시 봅니다."""
        pos = book.state.positions.get(symbol)
        if pos is not None and pos.entry_ts >= bar.t:
            return
        if self._step(job, book, cfg, bar.t, {symbol: bar}):
            for later in self._feed.minutes[(job.market, _name(job.market, symbol))]:
                if later.t > bar.t and later.t in rt.seen[symbol]:
                    self._step(job, book, cfg, later.t, {symbol: later})

    def _note_hold(self, job: _Job, book: Book, group: dict[str, Bar]) -> None:
        """'그냥 보유했다면'의 기준: 켠 뒤 종목마다 처음 거래된 봉의 시가."""
        if book.hold is None:
            book.hold = {"at": int(self._now()), "symbols": [i.symbol for i in job.cfg.symbols], "prices": {}, "splits": []}
        hold, before = book.hold, len(book.hold["prices"])
        for symbol, bar in group.items():
            if symbol in hold["symbols"] and symbol not in hold["prices"] and bar.v > 0 and symbol not in job.jumps:
                hold["prices"][symbol] = bar.o
        if len(hold["prices"]) != before:
            self.store.save_hold(job.aid)

    def _mark(self, job: _Job, book: Book) -> None:
        """평가에 쓰는 지금 가격 = 마지막으로 끝난 1분봉의 종가. 국내 종가 단일가도 평가에는 넣습니다."""
        marks = book.memo.setdefault("marks", {})
        for symbol in dict.fromkeys([*job.names, *(book.hold["symbols"] if book.hold else ())]):
            bar = self._feed.last_minute(job.market, symbol, job.m)
            if bar is not None and symbol not in job.jumps:
                marks[symbol] = bar.c
                if symbol in book.state.positions:
                    book.state.positions[symbol].last_price = bar.c

    def _foresee(self, job: _Job, book: Book, rt: _Runtime) -> None:
        """지금 시각의 판단을 미리 계산해 보여 줍니다. 상태는 바꾸지 않습니다."""
        book.planned, state, flags = None, book.state, _flags(self._wanted(job.run), book.state, job.error)
        if job.m >= job.day.trade_end_ts:
            rt.show(engine.decide(job.cfg, MarketView(job.m, job.day, {}), state, flags), job.m)
            return
        rush = book.memo.get("force") or _urgent(state, flags)
        at = job.m if rush else _boundary(job.cfg, job.day, job.m)
        if at > state.last_cycle_ts or state.day != job.day.date:
            planned, decision = self._decide(job, book, job.cfg, flags, at)
            book.planned = planned.pending
            rt.show(decision, at)

    def _after(self, job: _Job, book: Book) -> None:
        """자산 기록, 장 마감, 다 팔고 끄기."""
        memo, day, m = book.memo, job.day, job.m
        slot = (m - day.open_ts) // EQUITY_SEC
        if m < day.close_ts and slot > memo["slot"]:
            self.store.add_equity(job.aid, m, self._hold_pct(book))
            memo["slot"] = slot
        if m >= day.close_ts:
            watched = [*book.state.positions, *(book.hold["symbols"] if book.hold else ())]
            bars = [self._feed.last_minute(job.market, s, m) for s in watched]
            if m >= day.close_ts + CLOSE_WAIT_SEC or all(bar is not None and bar.t >= day.close_ts - 60 for bar in bars):
                self._close_day(job, book)

        run = self.store.run_state(job.aid)
        if run.stop_when_flat and not book.state.positions:
            book.state, book.planned = replace(book.state.copy(), pending={}), None
            if not self.store.set_run_state(job.aid, running=False, sell_now=(), stop_when_flat=False):
                raise OSError("다 판 뒤 끈 것을 저장하지 못함")
            self._rt[job.aid].show(None)
            self.events.add("STOP", "가진 종목을 모두 팔고 계좌를 껐습니다.", job.aid)
        elif any(s not in book.state.positions for s in run.sell_now):
            self.store.set_run_state(job.aid, sell_now=tuple(s for s in run.sell_now if s in book.state.positions))

    def _close_day(self, job: _Job, book: Book) -> None:
        memo, day = book.memo, job.day
        if book.state.day != day.date and memo["from"] <= day.open_ts:      # 하루 종일 봉이 없던 날도 거래일로 셉니다
            book.state = engine.begin_day(book.state, self._view(job, book, job.cfg, day.open_ts))
        book.state, book.planned = fills.drop_day_orders(book.state), None
        self.store.add_equity(job.aid, day.close_ts, self._hold_pct(book))
        memo["closed"] = True
        pnl, pct = self._day_pnl(book.state)
        self.events.day_summary(job.cfg, day.date, pnl, pct, *memo["trades"], len(book.state.positions))

    # ================================================================ 화면이 읽는 것
    @staticmethod
    def _hold_pct(book: Book) -> float | None:
        """처음 켠 때의 종목을 같은 금액으로 나눠 샀다면 지금 몇 %인지. 아직 첫 가격이 없는 종목은 0%로 셉니다."""
        if book.hold is None or not book.hold["prices"]:
            return None
        marks = book.memo.get("marks", {})
        gains = [marks.get(s, price) / price - 1.0 for s, price in book.hold["prices"].items()]
        return sum(gains) / len(book.hold["symbols"]) * 100.0

    @staticmethod
    def _day_pnl(state: AccountState) -> tuple[float, float]:
        if not state.day:
            return 0.0, 0.0
        pnl = equity_of(state) - state.day_start_equity
        return pnl, pnl / state.day_start_equity * 100.0 if state.day_start_equity > 0 else 0.0

    def _reason(self, aid: str, run) -> str:
        if run.auto_stop:
            return str(run.auto_stop.get("text") or "자동으로 멈췄습니다.")
        if not run.running:
            return "꺼져 있습니다."
        if aid in self._dead:
            return "오류로 멈췄습니다. 확인한 뒤 다시 켜 주세요."
        if self._auto_thread and not self.thread_alive():
            return "실행기가 멈춰 있어 매매하지 않습니다."
        rt = self._rt.get(aid)
        if rt is None or rt.decision is None:
            return "장이 열려 있으면 1분 안에, 닫혀 있으면 다음 장이 열릴 때 판단을 시작합니다."
        if rt.decision.account_code in engine.COUNTED:
            try:                    # 다음 판단은 몇 분에서 하루 뒤이므로, 그사이 체결된 것까지 지금 장부로 다시 셉니다
                book = self.store.book(aid)
                buying = sum(order.side == "BUY" for order in book.orders().values())
                return engine.account_line(buying, len(book.view().positions), len(_listed(self.store.raw_config(aid))))[1]
            except AccountError:
                pass
        return rt.decision.account_reason

    def _summary(self, aid: str) -> dict:
        meta, run = self.store.meta(aid), self.store.run_state(aid)
        out = {"id": aid, "kind": meta.kind, "name": meta.name, "market": meta.market, "archived": meta.archived,
               "created_at": meta.created_at, "running": self._is_on(aid), "buy_paused": run.buy_paused,
               "selling_all": run.stop_when_flat, "auto_stop": run.auto_stop, "equity": None, "invested": None, "return_pct": None, "hold_pct": None,
               "day_pnl": None, "positions": 0, "reason": self._reason(aid, run), "error": meta.error}
        try:
            book = self.store.book(aid)
        except AccountError as e:
            return {**out, "error": str(e), "reason": str(e)}
        state, invested = book.view(), book.ledger.invested
        equity = equity_of(state)
        hold = self._hold_pct(book)
        return {**out, "equity": round(equity, 6), "invested": invested,
                "return_pct": round((equity / invested - 1.0) * 100.0, 4) if invested > 0 else None,
                "hold_pct": None if hold is None else round(hold, 4), "day_pnl": round(self._day_pnl(state)[0], 6),
                "positions": len(state.positions)}

    def overview(self) -> list[dict]:
        """계좌마다 한 줄(보관한 계좌 포함). positions 는 가진 종목 수입니다."""
        out = []
        for meta in self.store.list(include_archived=True):
            try:
                with self.store.lock(meta.id):
                    out.append(self._summary(meta.id))
            except AccountError:                    # 그사이 지워짐
                continue
        return out

    def snapshot(self, aid: str) -> dict:
        """계좌 상세. 메모리에 있는 것만 읽습니다. seq 는 장부의 마지막 번호로, 바뀌었으면 기록과 성적을 다시 읽으면 됩니다."""
        with self.store.lock(aid):
            out, run, rt = self._summary(aid), self.store.run_state(aid), self._rt.get(aid)
            try:
                config = self.store.get_config(aid).to_dict()
            except AccountError:
                config = self.store.raw_config(aid)
            out.update(config=config, run=run.to_dict(), updated_at=rt.updated if rt and rt.updated else None)
            try:
                book = self.store.book(aid)
            except AccountError:
                return {**out, "cash": None, "holdings": [], "pending": [], "decision": None, "decided_at": None, "prices": {},
                        "names": {}, "gaps": [], "seq": 0}
            if rt is not None and rt.decision is not None and rt.decision_dict is None:
                rt.decision_dict = _plain(rt.decision)
            decision = rt.decision_dict if rt is not None else None
            state = book.view()
            # 판단한 뒤에 사거나 판 종목의 줄은 이제 맞지 않아 뺍니다(산 종목에 '주문을 걸었습니다'가 붙지 않게). 다음 판단에서 다시 생깁니다
            rows = {row["symbol"]: row for row in (decision["symbols"] if decision else ())
                    if row["status"] == "blocked" or (row["status"] == "holding") == (row["symbol"] in state.positions)}
            hold, orders, marks = book.hold, book.orders().values(), book.memo.get("marks", {})
            listed = _listed(config)
            names = {**book.memo.get("names", {}), **{s: name for s, name in listed.items() if name}}

            def named(row: dict) -> dict:
                return {**row, "name": names.get(row["symbol"], "")}
            out.update(
                cash=state.cash, realized_pnl=book.ledger.realized_pnl, day=state.day or None, day_halted=state.day_halted,
                day_pnl_pct=round(self._day_pnl(state)[1], 4), holdings=[
                    self._holding(names.get(symbol, ""), pos, rows.get(symbol) or {}) for symbol, pos in state.positions.items()],
                pending=[named(asdict(order)) for order in orders],
                decision={**decision, "symbols": [named(row) for row in rows.values()]} if decision else None, names=names,
                prices={s: marks[s] for s in dict.fromkeys([*listed, *state.positions, *(order.symbol for order in orders)])
                        if s in marks},             # 가졌거나 주문을 건 종목은 1분마다, 나머지는 판단할 때마다 바뀝니다
                decided_at=rt.decided_at if rt is not None else None, seq=book.ledger.seq, gaps=list(book.memo.get("gaps", [])),
                hold={"at": hold["at"], "symbols": list(hold["symbols"])} if hold else None)
            return out

    @staticmethod
    def _holding(name: str, pos, row: dict) -> dict:
        gain, spent = (pos.last_price - pos.entry_price) * pos.qty - pos.cost_buy, pos.entry_price * pos.qty + pos.cost_buy
        method = METHODS.get(pos.method_id)
        live = row.get("status") == "holding"
        return {"symbol": pos.symbol, "name": name, "qty": pos.qty, "entry_price": pos.entry_price,
                "entry_ts": pos.entry_ts, "entry_day": pos.entry_day, "days_held": pos.days_held, "last_price": pos.last_price,
                "value": round(pos.qty * pos.last_price, 6), "pnl": round(gain, 6), "pnl_pct": round(gain / spent * 100.0, 4),
                "method_id": pos.method_id, "method_name": method.spec.name if method else pos.method_id,
                "stop_price": row.get("stop_price") if live else pos.stop_price,
                "stop_code": row.get("stop_code") if live else pos.stop_code,
                "target_price": row.get("target_price"), "reason": row.get("reason", "")}

    def stats(self, aid: str) -> dict:
        """{"total", "by_method", "by_symbol", "curve"}. pnl(판 것) + open_pnl(안 판 것)의 합 = 평가액 − 넣은 돈."""
        with self.store.lock(aid):
            events, points = self.store.read_events(aid), self.store.read_equity(aid)
            last = {s: pos.last_price for s, pos in self.store.book(aid).view().positions.items()}
            market = self.store.meta(aid).market
        out = ledger.stats(events, last)
        started = next(e["ts"] for e in reversed(events) if e["type"] in ("open", "reset"))
        recent, curve, days = self._now() - CURVE_FINE_SEC, [], {}
        for point in points:
            if point["ts"] < started:
                continue
            if point["ts"] >= recent:
                curve.append(point)
            else:
                days[mt.local_date(market, point["ts"])] = point
        return {**out, "curve": [*days.values(), *curve]}

    def ledger_page(self, aid: str, before: int | None = None, limit: int = 50) -> dict:
        """장부 최신순. 다음 쪽은 before=next_before 로 부릅니다. 더 없으면 None."""
        limit = max(1, min(int(limit), 200))
        rows = [e for e in reversed(self.store.read_events(aid)) if before is None or e["seq"] < before]
        page = rows[:limit]
        return {"rows": page, "next_before": page[-1]["seq"] if len(rows) > limit else None}

    def chart(self, aid: str, symbol: str, bar: str | None = None) -> dict:
        """{"symbol", "bar", "bars": [[시작 시각, 시, 고, 저, 종, 거래량]], "marks": [{t, ts, side, price, …}]}.

        실행기가 받아 둔 봉을 쓰고, 없으면(켠 적이 없거나 장이 닫힌 동안 서버를 다시 켬) 그때 받습니다. 받지 못하면 bars 가 비어 있습니다.
        bar: 1m·5m·15m·1d.
        """
        with self.store.lock(aid):
            cfg = self.store.get_config(aid)
            if symbol not in {i.symbol for i in cfg.symbols} | set(self.store.book(aid).view().positions):
                raise KeyError(symbol)
        bar = bar or cfg.bar
        if bar != "1d" and bar not in BAR_SECONDS:
            raise ValueError("봉은 1m, 5m, 15m, 1d 중 하나여야 합니다")
        name = _name(cfg.market, symbol)
        rows = (self._chart_rows(cfg.market, name, bar) or self._feed.chart_rows(cfg.market, name, bar))[-CHART_BARS:]
        marks, ratio = [], 1.0
        if rows:
            starts = [row[0] for row in rows]
            for e in reversed(self.store.read_events(aid)):
                if e["type"] == "reset" or e["ts"] < starts[0]:
                    break
                if e.get("symbol") != symbol:
                    continue
                if e["type"] == "split":
                    ratio *= e["price_ratio"]       # 봉은 분할을 반영한 가격이라 그 앞의 체결 가격도 맞춥니다
                elif e["type"] in ("buy", "sell"):
                    marks.append({"t": starts[bisect_right(starts, e["ts"]) - 1], "ts": e["ts"], "side": e["type"].upper(),
                                  "price": round(e["price"] * ratio, 6), "qty": round(e["qty"] / ratio, 6),
                                  "method_id": e.get("method"), "reason_code": e.get("reason_code"), "reason": e.get("reason")})
        return {"symbol": symbol, "bar": bar, "bars": rows, "marks": marks[::-1]}

    def _chart_rows(self, market: str, name: str, bar: str) -> list[list]:
        def longest(table: dict, fits) -> Bars | None:
            return max((kept.bars for key, kept in list(table.items()) if key[:2] == (market, name) and fits(key)),
                       key=lambda bars: len(bars.t), default=None)

        if bar == "1d":
            found = longest(self._feed.daily, lambda key: True)
            return rows_of(found) if found is not None else []
        found = longest(self._feed.bars, lambda key: key[2] == bar)
        if found is not None:
            return rows_of(found)
        size, out = BAR_SECONDS[bar], []
        for finer in ("5m", "1m"):                  # 더 짧은 봉이 있으면 합쳐서 보여 줍니다
            found = longest(self._feed.bars, lambda key: key[2] == finer) if BAR_SECONDS[finer] < size else None
            if found is not None:
                for t, o, h, l, c, v in rows_of(found):
                    start = t - t % size            # 두 시장 모두 장 시작이 15분 단위라 시각을 그대로 나눠도 됩니다
                    if out and out[-1][0] == start:
                        row = out[-1]
                        row[2], row[3], row[4], row[5] = max(row[2], h), min(row[3], l), c, row[5] + v
                    else:
                        out.append([start, o, h, l, c, v])
                break
        return out

    # ================================================================ 스레드
    def thread_alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start_thread(self) -> None:
        """스레드를 켭니다. 이미 있으면 그대로 두고, 멈추는 중이면 계속 돌게 합니다. 이 뒤로는 계좌를 켤 때 함께 켜집니다."""
        with self._thread_lock:
            self._stop.clear()
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="paper-hub", daemon=True)
                self._thread.start()
            self._auto_thread = True        # 스레드가 돈 뒤에. 켜는 사이에 읽은 화면이 죽은 스레드로 보지 않게

    def enable_thread(self) -> None:
        """서버가 뜰 때: 켜진 계좌가 있으면 지금, 없으면 처음 켤 때 스레드를 시작합니다."""
        if any(self._is_on(aid) for aid in self.store.ids()):
            self.start_thread()
        else:
            with self._thread_lock:
                self._auto_thread = True

    def stop_thread(self, timeout: float = 10.0) -> None:
        with self._thread_lock:
            self._auto_thread = False
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _loop(self) -> None:
        try:
            while True:
                stopped = self._stop.wait(60.0 - (self._now() - WAKE_SEC) % 60.0)
                if stopped:
                    with self._thread_lock:         # 멈추는 것과 다시 켜는 것이 엇갈려도 스레드가 둘이 되지 않게
                        if self._stop.is_set():
                            self._thread = None
                            return
                    continue
                self.run_once()
        except BaseException as e:  # noqa: BLE001  스레드가 죽은 채 '켜짐'으로 남지 않게(ADR-0017)
            logger.critical(f"{self.store.TAG} 실행기가 오류로 멈췄습니다({type(e).__name__})", exc_info=e)
            self._stop_everyone()
            with self._thread_lock:
                self._thread = None

    def _stop_everyone(self) -> None:
        text = "가상 매매 실행기가 오류로 멈춰 켜진 계좌를 모두 껐습니다. 가진 종목의 손절도 멈춘 상태입니다. 확인한 뒤 다시 켜 주세요."
        for aid in self.store.ids():
            try:
                if self._is_on(aid):
                    self._auto_stop(aid, "CRASH", text)
            except Exception as e:  # noqa: BLE001  한 계좌를 멈추지 못해도 나머지는 멈춥니다
                logger.error(f"{self.store.TAG} {aid} 자동 정지 실패({type(e).__name__})")


def _plain(decision) -> dict:
    """판단을 화면에 보낼 모양(설계 6장의 JSON)으로."""
    out = asdict(decision)
    out["intents"] = list(out["intents"])
    out["symbols"] = [{**row, "checks": {key: list(checks) for key, checks in row["checks"].items()}} for row in out["symbols"]]
    return out
