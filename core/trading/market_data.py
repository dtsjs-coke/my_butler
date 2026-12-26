"""시세 저장소. 가상 계좌·실거래·백테스트가 쓰는 가격을 한 곳에서 받아 나눠 줍니다. 설계: docs/trading_design.md 8.2

    data = get_market_data()
    data.minute_bars("US", ["AAA"], since_ts, priority)     # 마감된 1분봉. 받지 못한 종목은 결과에 없음
    data.decision_bars("US", "AAA", "5m", 400)              # 판단 봉
    data.daily_bars("US", "AAA", 300)                       # 전 거래일까지
    ref = data.history("US", "AAA", "1d", start, end, None) # 백테스트용 파일. ref.bars()

규칙
- 봉 시각은 시작 시각, 정규장만, 끝나지 않은 봉은 내보내지 않습니다.
- 한 종목의 분봉은 지난 거래일까지 한 출처(toss 또는 yahoo)입니다. 토스가 안 되면 그 종목 전체를 Yahoo 로 바꾸고
  그날은 되돌리지 않습니다(오늘 토스 봉이 있으면 3분 연속 실패한 뒤에 바꿈). 실거래 호출(priority 0·1)은 토스만 씁니다.
- 저장한 분봉·백테스트 시세를 쓰기 전에 일봉을 갱신해, 수정주가가 달라졌으면 그 종목의 저장분을 버립니다.
- 잠금 순서: series.lock → self._lock. self._lock 을 쥔 채 다른 잠금을 기다리지 않습니다.
- 저장 파일(data/trade_cache)은 저장소·S9 전송·백업에 넣지 않습니다. 시세는 본인 매매용입니다.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np
import requests

from core.trading import market_time as mt
from core.trading import storage
from core.trading.models import BAR_SECONDS, MARKETS, Bars, MarketDay, day_number
from core.trading.toss_client import DOWNLOAD, LIVE, NORMAL, get_toss_client

logger = logging.getLogger("vwap_bot")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_CACHE_DIR = os.path.join(PROJECT_ROOT, "data", "trade_cache")

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0"}
YAHOO_TIMEOUT = (5, 10)
YAHOO_TOTAL_SEC = 30.0
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_CACHE_BYTES = 300 * 1024 * 1024

CLOSE_DELAY_SEC = 3              # 봉 끝 시각 + 3초가 지나야 마감으로 봅니다
AFTER_CLOSE_SEC = 120            # 장이 끝나고 이만큼 지난 뒤 받았으면 그날 봉은 더 묻지 않음
CLIP_RATIO = 0.05                # 미국 분봉의 튀는 고가·저가를 자르는 폭
ADJUST_TOLERANCE = 0.005         # 겹치는 종가가 이보다 다르면 전부 다시 받음
SPLIT_THRESHOLD = 0.01
ADJUST_RETRY_SEC = 300
TOSS_PAGE = 200
TODAY_MAX_PAGES = 3
DAY_PAGES = 2                    # 지난 거래일 하루치
MAX_LOOKBACK_DAYS = 90           # 지난 분봉을 거슬러 가는 달력일
MAX_EMPTY_DAYS = 5               # 연달아 이만큼 봉이 없으면 더 거슬러 가지 않음
YAHOO_CHUNK_DAYS = {"1m": 7, "5m": 59, "15m": 59}
YAHOO_RANGE_DAYS = {"1m": 30, "5m": 60, "15m": 60}
FETCH_WORKERS = 4
MAX_COUNT = 620                  # 판단 봉을 한 번에 주는 최대. 기법이 쓰는 최대 600개 + 받는 사이 끝난 봉 몫
FAIL_RETRY_SEC = 60              # 일봉·종목 목록을 받지 못하면 이 시간 동안 다시 부르지 않음
SWITCH_AFTER_FAILS = 3           # 오늘 토스 봉이 있는 종목은 이만큼 연달아(1분에 한 번 셈) 실패해야 Yahoo 로 바꿈
CHECK_DAYS = 300                 # 저장분의 가격 기준을 확인하는 일봉 길이(Yahoo). 토스는 한 쪽
SYMBOLS_KEEP_DAYS = 7            # 이 안에 받은 종목 목록은 바로 쓰고 새 목록은 뒤에서 받음
STOCK_MARKETS = {"US": ("NYSE", "NASDAQ", "AMEX", "US_ETC"), "KR": ("KOSPI", "KOSDAQ", "KR_ETC")}
SYMBOL_RE = {"US": re.compile(r"[A-Z]{1,5}(\.[A-Z]{1,2})?"), "KR": re.compile(r"[0-9][0-9A-Z]{5}")}
ROW_NAMES = ("t", "o", "h", "l", "c", "v")


@dataclass(frozen=True)
class Quote:
    price: float
    ts: int                      # 토스가 알려 준 시각. 없으면 0


class HistoryError(Exception):
    """백테스트용 시세를 받지 못함. str(e) 는 사용자에게 보여 줄 수 있는 문장."""

    def __init__(self, symbol: str, reason: str):
        super().__init__(f"{symbol} 시세를 받지 못했습니다. {reason}")
        self.symbol, self.reason = symbol, reason


@dataclass(frozen=True)
class HistoryRef:
    market: str
    symbol: str
    bar: str
    path: str                    # .npz (t,o,h,l,c,v,day)
    source: str
    count: int
    first_ts: int
    last_ts: int
    notes: list = field(default_factory=list)

    def bars(self) -> Bars:
        with np.load(self.path, allow_pickle=False) as z:
            return Bars(*(z[k] for k in ("t", "o", "h", "l", "c", "v", "day")), source=self.source)


def last_trade_ts(bars: Bars) -> int | None:
    """마지막으로 거래가 있었던 봉의 시작 시각. 거래 없는 분(거래량 0)은 세지 않습니다."""
    traded = np.nonzero(bars.v > 0)[0]
    return int(bars.t[traded[-1]]) if len(traded) else None


# ---------------------------------------------------------------- 봉 다루기 (행: t,o,h,l,c,v)
def _empty() -> np.ndarray:
    return np.zeros((0, 6))


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return math.nan


def _valid(row) -> bool:
    _t, o, h, low, c, v = row
    return (all(math.isfinite(x) for x in row) and min(o, h, low, c) > 0 and h >= low and v >= 0)


def _merge(old: np.ndarray, new: np.ndarray) -> np.ndarray:
    """시각이 같으면 새 값. 시각 순으로 정렬."""
    if not len(new):
        return old
    both = np.concatenate([new, old])
    _values, index = np.unique(both[:, 0], return_index=True)     # 처음 나온 것(=new)을 남김
    return both[index]


def _between(rows: np.ndarray, start: float, end: float) -> np.ndarray:
    return rows[(rows[:, 0] >= start) & (rows[:, 0] < end)]


def _clip(rows: np.ndarray) -> tuple[np.ndarray, int]:
    """고가·저가가 시가·종가·직전 종가 범위에서 5% 넘게 벗어나면 그 범위 끝으로 자릅니다(앞날의 봉은 쓰지 않음)."""
    if not len(rows):
        return rows, 0
    o, h, low, c = rows[:, 1], rows[:, 2], rows[:, 3], rows[:, 4]
    previous = np.concatenate([o[:1], c[:-1]])
    top = np.maximum(np.maximum(o, c), previous)
    bottom = np.minimum(np.minimum(o, c), previous)
    high_out, low_out = h > top * (1 + CLIP_RATIO), low < bottom * (1 - CLIP_RATIO)
    count = int(high_out.sum() + low_out.sum())
    if count:
        rows = rows.copy()
        rows[:, 2] = np.where(high_out, top, h)
        rows[:, 3] = np.where(low_out, bottom, low)
    return rows, count


def _aggregate(rows: np.ndarray, day: MarketDay, seconds: int, asof: float) -> np.ndarray:
    """거래가 있는 1분봉을 장 시작부터의 칸에 모읍니다. 아직 끝나지 않은 칸은 내지 않습니다."""
    rows = _between(rows, day.open_ts, day.close_ts)
    rows = rows[rows[:, 5] > 0]
    if not len(rows):
        return _empty()
    bucket = ((rows[:, 0] - day.open_ts) // seconds).astype(np.int64)
    _values, start = np.unique(bucket, return_index=True)
    end = np.append(start[1:], len(rows)) - 1
    out = np.column_stack([
        day.open_ts + bucket[start] * seconds, rows[start, 1], np.maximum.reduceat(rows[:, 2], start),
        np.minimum.reduceat(rows[:, 3], start), rows[end, 4], np.add.reduceat(rows[:, 5], start)])
    closes = np.minimum(out[:, 0] + seconds, day.close_ts)
    return out[closes + CLOSE_DELAY_SEC <= asof]


def _to_bars(rows: np.ndarray, days: np.ndarray, source: str) -> Bars:
    return Bars(rows[:, 0].astype(np.int64), *(rows[:, i].astype(np.float64) for i in range(1, 6)),
                day=days.astype(np.int32), source=source)


def _days_of(market: str, rows: np.ndarray) -> np.ndarray:
    return np.array([day_number(mt.local_date(market, t)) for t in rows[:, 0]], dtype=np.int32)


def _differs(old: np.ndarray, new: np.ndarray, checks: int = 5) -> bool:
    """겹치는 마지막 봉들의 종가가 0.5% 넘게 다른지(수정주가가 바뀐 것)."""
    if not len(old) or not len(new):
        return False
    _t, i, j = np.intersect1d(old[:, 0], new[:, 0], return_indices=True)
    a, b = old[i[-checks:], 4], new[j[-checks:], 4]
    return bool(len(a)) and bool(np.any(np.abs(a - b) > np.abs(a) * ADJUST_TOLERANCE))


def _basis_changed(old: np.ndarray, new: np.ndarray) -> bool:
    """일봉의 가격 기준이 달라졌는지. 겹치는 날이 하나도 없어도 달라진 것으로 봅니다."""
    return not len(np.intersect1d(old[:, 0], new[:, 0])) or _differs(old, new)


def _default_yahoo_get(url: str, params: dict) -> tuple[int, bytes]:
    deadline = time.monotonic() + YAHOO_TOTAL_SEC
    with requests.get(url, params=params, headers=YAHOO_HEADERS, timeout=YAHOO_TIMEOUT, stream=True,
                      allow_redirects=False) as response:
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES or time.monotonic() > deadline:
                raise requests.exceptions.ContentDecodingError("응답이 너무 크거나 느립니다")
        return response.status_code, b"".join(chunks)


class _Series:
    """(시장, 종목) 하나의 분봉. source 가 정해지면 today 와 past 는 모두 그 출처입니다."""

    def __init__(self):
        self.lock = threading.RLock()          # today·source
        self.fill_lock = threading.Lock()      # 지난 거래일 채우기(한 번에 하나)
        self.source = None
        self.date = ""                         # today 가 속한 현지 날짜
        self.today = _empty()
        self.asof = 0.0                        # today 를 받은 시각
        self.tried = None                      # (분, 성공, 실패한 호출 종류{실거래 여부})
        self.fails = {}                        # "today"·"past" → (연달아 실패한 분 수, 마지막으로 센 분)
        self.past = {}                         # 날짜 → (MarketDay, rows)
        self.version = 0                       # past 를 비울 때마다 늘어남

    def switch(self, source):
        if self.source != source:
            self.source, self.today, self.asof = source, _empty(), 0.0
            self.past, self.version, self.fails = {}, self.version + 1, {}

    def miss(self, kind, minute) -> int:
        count, last = self.fails.get(kind, (0, None))
        if last != minute:
            count += 1
        self.fails[kind] = (count, minute)
        return count


class MarketData:
    """client: TossClient. yahoo_get(url, params) -> (상태 코드, 본문 bytes). now: 현재 시각(초)."""

    def __init__(self, client=None, yahoo_get=None, cache_dir=None, now=time.time, max_cache_bytes=MAX_CACHE_BYTES):
        self._client = client or get_toss_client()
        self._yahoo_get = yahoo_get or _default_yahoo_get
        self._dir = cache_dir or DEFAULT_CACHE_DIR
        self._now = now
        self._max_cache = max_cache_bytes
        self._lock = threading.Lock()
        self._locks = {}
        self._series = {}
        self._calendar = {}
        self._calendar_failed = {}
        self._adjust = {}
        self._kr_suffix = {}
        self._symbols = {}
        self._symbols_failed = {}
        self._symbols_busy = set()
        self._daily = {}                       # (시장, 종목, 출처) → {rows, first, asof, opened}
        self._daily_failed = {}                # (시장, 종목, 출처) → {실거래 여부: 실패한 시각}
        self._size = None                      # 저장 파일 크기의 합(처음 저장할 때 셈)
        self.dropped = 0                       # 값이 이상해 버린 봉 수
        self.clipped = 0                       # 튀는 고가·저가를 자른 횟수

    # ------------------------------------------------------------ 공통
    def _named_lock(self, key):
        with self._lock:
            return self._locks.setdefault(key, threading.Lock())

    @staticmethod
    def _symbol(market: str, symbol: str) -> str:
        """토스 표기(BRK.B)로 통일. 형식이 틀리면 ValueError (파일 이름에도 쓰므로)."""
        if market not in MARKETS:
            raise ValueError("시장은 US 또는 KR 이어야 합니다")
        if not isinstance(symbol, str):
            raise ValueError("종목 코드는 글자여야 합니다")
        text = symbol.strip().upper()
        if market == "US":
            text = text.replace("-", ".")
        if not SYMBOL_RE[market].fullmatch(text):
            raise ValueError("종목 코드 형식이 올바르지 않습니다")
        return text

    def _toss(self, path, group, priority, params):
        """성공하면 result, 아니면 None."""
        if not self._client.configured:
            return None
        result = self._client.request("GET", path, group=group, priority=priority, params=params)
        return result.data if result.outcome == "ok" else None

    def _toss_candles(self, symbol, interval, priority, count=TOSS_PAGE, before=None, adjusted=True):
        """(행 목록, nextBefore). 실패하면 None. 1분봉 시각은 시작 시각으로 바꾸고, 일봉은 거래일 문자열로 둡니다."""
        params = {"symbol": symbol, "interval": interval, "count": int(count), "adjusted": "true" if adjusted else "false"}
        if before:
            params["before"] = before
        data = self._toss("/api/v1/candles", "MARKET_DATA_CHART", priority, params)
        if not isinstance(data, dict) or not isinstance(data.get("candles"), list):
            return None
        rows = []
        for item in data["candles"][:TOSS_PAGE]:
            try:
                stamp = item["timestamp"]
                key = mt.parse_iso(stamp) - 60 if interval == "1m" else str(stamp)[:10]
                if interval != "1m":
                    day_number(key)
                values = [_number(item.get(k)) for k in
                          ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")]
            except (TypeError, KeyError, ValueError):
                self.dropped += 1
                continue
            if _valid([0.0, *values]):
                rows.append((key, *values))
            else:
                self.dropped += 1
        next_before = data.get("nextBefore")
        return rows, next_before if isinstance(next_before, str) else None

    def _yahoo(self, market, symbol, params):
        """Yahoo chart 의 result[0]. 실패하면 None. 국내는 .KS 다음 .KQ."""
        if market == "US":
            names = [symbol.replace(".", "-")]
        else:
            suffixes = [".KS", ".KQ"]
            known = self._kr_suffix.get(symbol)
            if known:
                suffixes.sort(key=lambda s: s != known)
            names = [symbol + s for s in suffixes]
        for name in names:
            found = self._yahoo_raw(name, params)
            if found is not None:
                if market == "KR":
                    self._kr_suffix[symbol] = name[-3:]
                return found
        return None

    def _yahoo_raw(self, name, params):
        try:
            status, body = self._yahoo_get(YAHOO_URL.format(symbol=name), dict(params))
            if status != 200 or len(body) > MAX_RESPONSE_BYTES:
                return None
            result = json.loads(body)["chart"]["result"][0]
            return result if isinstance(result, dict) else None
        except Exception as e:                  # 통신 실패, 모양이 다른 응답
            logger.info(f"[시세] Yahoo 응답을 쓰지 못함 ({type(e).__name__})")
            return None

    def _yahoo_rows(self, result):
        """chart result → (t,o,h,l,c,v) 행. 분할만 반영된 close 를 씁니다(adjclose 는 쓰지 않음)."""
        rows = []
        try:
            stamps = result.get("timestamp") or []
            quote = (result.get("indicators", {}).get("quote") or [{}])[0]
            columns = [quote.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
            for i, stamp in enumerate(stamps):
                values = [col[i] if i < len(col) else None for col in columns]
                if all(x is None for x in values[:4]):
                    continue                    # 거래가 없어 비어 있는 칸
                row = [float(stamp), *(_number(x) for x in values[:4]), _number(values[4] or 0)]
                if _valid(row):
                    rows.append(row)
                else:
                    self.dropped += 1
        except (AttributeError, TypeError, ValueError, IndexError):
            return _empty()
        return _merge(_empty(), np.array(rows, dtype=float)) if rows else _empty()

    # ------------------------------------------------------------ 장 운영
    def market_day(self, market, date, priority=NORMAL, fetch=True) -> MarketDay | None:
        """그 날의 정규장. None = 휴장. 장 운영 정보를 못 받으면 기본 규칙(source="rule")."""
        day_number(date)
        if market not in MARKETS:
            raise ValueError("시장은 US 또는 KR 이어야 합니다")
        if mt.is_weekend(date):
            return None
        table = self._calendar.get(market)
        if table is None or date not in table:          # 이미 아는 날은 잠금 없이 답함
            with self._named_lock(("calendar", market)):
                table = self._calendar.get(market)
                if table is None:
                    table = self._calendar[market] = self._read_json(f"calendar_{market}.json") or {}
                failed = self._calendar_failed.get((market, date), -math.inf)
                if date not in table and fetch and self._now() - failed >= ADJUST_RETRY_SEC:
                    found = self._fetch_calendar(market, date, priority)
                    if date in found:
                        table.update(found)
                        self._write_json(f"calendar_{market}.json", table)
                    else:
                        self._calendar_failed[(market, date)] = self._now()
        if date not in table:
            return mt.rule_day(market, date)
        entry = table[date]
        if entry is None:
            return None
        try:
            return mt.make_day(market, date, entry[0], entry[1], "toss")
        except (TypeError, ValueError, IndexError):
            return mt.rule_day(market, date)

    def _fetch_calendar(self, market, date, priority) -> dict:
        """{날짜: [개장, 마감] 또는 None}. 물어본 날짜가 맞지 않으면 빈 dict."""
        data = self._toss(f"/api/v1/market-calendar/{market}", "MARKET_INFO", priority, {"date": date})
        if not isinstance(data, dict) or not isinstance(data.get("today"), dict) or data["today"].get("date") != date:
            return {}
        out, seen = {}, {}
        for name in ("today", "previousBusinessDay", "nextBusinessDay"):
            try:
                info = data[name]
                day = info["date"]
                day_number(day)
                seen[name] = day
                session = info if market == "US" else info.get("integrated")
                regular = session.get("regularMarket") if session else None
                if regular is None:
                    out[day] = None
                    continue
                start, end = mt.parse_iso(regular["startTime"]), mt.parse_iso(regular["endTime"])
                if start < end:
                    out[day] = [start, end]
            except (TypeError, KeyError, AttributeError, ValueError):
                continue
        for first, last in (("previousBusinessDay", "today"), ("today", "nextBusinessDay")):
            if first in seen and last in seen and 0 < day_number(seen[last]) - day_number(seen[first]) <= 15:
                between = mt.shift(seen[first], 1)
                while between < seen[last]:            # 영업일 사이에 낀 평일은 휴장
                    if not mt.is_weekend(between):
                        out[between] = None
                    between = mt.shift(between, 1)
        return out

    # ------------------------------------------------------------ 1분봉
    def _get_series(self, market, symbol, priority) -> _Series:
        """실거래 호출인데 함께 쓰는 묶음이 Yahoo 면, 토스만 담는 묶음을 따로 씁니다(섞지도 되돌리지도 않음)."""
        with self._lock:                               # self._lock 을 쥔 채 series.lock 을 기다리지 않음
            shared = self._series.setdefault((market, symbol, "shared"), _Series())
        self._roll(market, shared)
        if priority <= LIVE and shared.source == "yahoo":
            with self._lock:
                live = self._series.setdefault((market, symbol, "live"), _Series())
            self._roll(market, live)
            return live
        return shared

    def _roll(self, market, series):
        with series.lock:
            today = mt.local_date(market, self._now())
            if series.date != today:
                # 날짜가 바뀌면 출처를 다시 고릅니다. 지난 날은 저장해 둔 파일에서 다시 읽습니다.
                series.date, series.source, series.today, series.asof = today, None, _empty(), 0.0
                series.tried, series.fails = None, {}
                series.past, series.version = {}, series.version + 1

    def _refresh_today(self, market, symbol, series, priority) -> bool:
        """오늘 1분봉을 지금 분까지 맞춥니다. 같은 분에는 호출 종류(실거래·그 밖)마다 한 번만 요청합니다. 실패하면 False."""
        live = priority <= LIVE
        with series.lock:
            now = self._now()
            day = self.market_day(market, series.date, priority)
            if day is None or now < day.open_ts + 60 + CLOSE_DELAY_SEC:
                return True
            if live and series.source == "yahoo":
                return False
            if series.source is not None and series.asof >= day.close_ts + AFTER_CLOSE_SEC:
                return True
            minute = int((now - CLOSE_DELAY_SEC) // 60)
            failed = set()
            if series.tried and series.tried[0] == minute:
                _minute, ok, failed = series.tried
                if ok or live in failed:
                    return ok
            ok = self._fetch_today(market, symbol, series, day, priority, now)
            series.tried = (minute, ok, failed if ok else failed | {live})
            return ok

    def _fetch_today(self, market, symbol, series, day, priority, now) -> bool:
        live = priority <= LIVE
        if series.source != "yahoo" and self._client.configured:
            rows = self._toss_today(symbol, series, day, priority, now)
            if rows is not None:
                series.switch("toss")
                series.today, series.asof = _merge(series.today, rows), now
                series.fails.pop("today", None)
                return True
            if series.source == "toss" and len(series.today):
                count = series.miss("today", int((now - CLOSE_DELAY_SEC) // 60))
                if count < SWITCH_AFTER_FAILS:
                    return False                       # 잠깐 끊긴 것: 받아 둔 봉을 씀
        if live:
            return False
        fresh = series.source != "yahoo"
        since = day.open_ts if fresh or not len(series.today) else series.today[-1, 0] - 180
        result = self._yahoo(market, symbol, {"interval": "1m", "period1": int(since), "period2": int(now),
                                              "includePrePost": "false"})
        if result is None:
            return False
        rows = self._closed_minutes(self._yahoo_rows(result), day, now)
        series.switch("yahoo")                        # Yahoo 를 받은 뒤에만 바꿈
        series.today, series.asof = _merge(series.today, rows), now
        return True

    @staticmethod
    def _closed_minutes(rows, day, asof):
        rows = _between(rows, day.open_ts, day.close_ts)
        rows = rows[(rows[:, 0] % 60 == 0) & (rows[:, 0] + 60 + CLOSE_DELAY_SEC <= asof)]
        return rows

    def _toss_today(self, symbol, series, day, priority, now):
        have = series.today if series.source == "toss" else _empty()
        target = have[-1, 0] if len(have) else day.open_ts
        before = mt.to_iso(day.close_ts) if now > day.close_ts else None
        count = min(TOSS_PAGE, int((min(now, day.close_ts) - target) // 60) + 6) if len(have) else TOSS_PAGE
        collected = []
        for _page in range(TODAY_MAX_PAGES):
            got = self._toss_candles(symbol, "1m", priority, count=max(count, 1), before=before)
            if got is None:
                return None
            rows, before = got
            collected += rows
            if not rows or not before or min(r[0] for r in rows) <= target:
                break
        rows = np.array(collected, dtype=float) if collected else _empty()
        return self._closed_minutes(_merge(_empty(), rows), day, now)

    def minute_bars(self, market, symbols, since_ts, priority) -> dict:
        """{종목: 마감된 1분봉}. 시작 시각이 since_ts 이상인 것. 받지 못한 종목은 결과에 넣지 않습니다
        (실거래가 아니면 이미 받은 봉이 있을 때는 그것을 돌려줍니다)."""
        names = list(dict.fromkeys(self._symbol(market, s) for s in symbols))

        def one(symbol):
            series = self._get_series(market, symbol, priority)
            ok = self._refresh_today(market, symbol, series, priority)
            with series.lock:
                if (not ok and (priority <= LIVE or series.source is None)) or (
                        priority <= LIVE and series.source == "yahoo"):
                    return symbol, None
                parts = [(day, rows) for _d, (day, rows) in sorted(series.past.items())]
                rows = np.concatenate([r for _d, r in parts] + [series.today])
                rows = rows[rows[:, 0] >= since_ts]
                source = series.source or "toss"
            rows = self._clean(market, rows)
            return symbol, _to_bars(rows, _days_of(market, rows), source)

        if len(names) <= 1:
            found = [one(s) for s in names]
        else:
            with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
                found = list(pool.map(one, names))
        return {symbol: bars for symbol, bars in found if bars is not None}

    def _clean(self, market, rows):
        if market != "US":
            return rows
        rows, count = _clip(rows)
        self.clipped += count
        return rows

    # ------------------------------------------------------------ 판단 봉
    def decision_bars(self, market, symbol, bar: str, count: int, priority=NORMAL, max_fetch=None) -> Bars:
        """마감된 판단 봉 최근 count 개(최대 MAX_COUNT). 오늘 → 최근 날 순서로 채웁니다.
        max_fetch: 이번에 새로 받을 지난 거래일 수(None = 필요한 만큼). 다른 스레드가 채우는 중이면 있는 것만 돌려줍니다."""
        symbol = self._symbol(market, symbol)
        seconds = BAR_SECONDS[bar]
        count = max(1, min(int(count), MAX_COUNT))
        # 분할 뒤의 옛 저장분을 버리기 위한 확인. 확인하지 못했으면 지난 날은 쓰지 않고 오늘 봉만 줍니다.
        checked = self._daily_sync(market, symbol, None, priority) is not None
        series = self._get_series(market, symbol, priority)
        ok = self._refresh_today(market, symbol, series, priority)
        if not ok and priority <= LIVE:
            return _to_bars(_empty(), np.zeros(0), "toss")
        if checked and series.fill_lock.acquire(blocking=False):
            try:
                self._fill_past(market, symbol, series, seconds, count, priority, max_fetch)
            finally:
                series.fill_lock.release()
        rows, days, source = self._assemble(market, series, seconds, with_past=checked)
        if priority <= LIVE and source != "toss":           # 도중에 다른 호출이 출처를 바꾼 경우
            return _to_bars(_empty(), np.zeros(0), "toss")
        return _to_bars(rows[-count:], days[-count:], source)

    def _assemble(self, market, series, seconds, with_past=True):
        with series.lock:
            past = [series.past[d] for d in sorted(series.past)] if with_past else []
            today, asof, source = series.today, series.asof, series.source or "toss"
            day = self.market_day(market, series.date, fetch=False)
        parts = [(d, _aggregate(self._clean(market, r), d, seconds, math.inf)) for d, r in past]
        if day is not None and len(today):
            parts.append((day, _aggregate(self._clean(market, today), day, seconds, asof)))
        rows = np.concatenate([r for _d, r in parts] + [_empty()])
        days = np.concatenate([np.full(len(r), day_number(d.date)) for d, r in parts] + [np.zeros(0)])
        return rows, days, source

    def _fill_past(self, market, symbol, series, seconds, count, priority, max_fetch):
        live = priority <= LIVE
        for _attempt in range(2):                      # 도중에 출처가 바뀌면 한 번 더
            with series.lock:
                if series.source is None:
                    series.source = "toss" if self._client.configured or live else "yahoo"
                source, version = series.source, series.version
            have = len(self._assemble(market, series, seconds)[0])
            fetched, empty_days, failed = 0, 0, False
            date = series.date
            for _step in range(MAX_LOOKBACK_DAYS):
                date = mt.shift(date, -1)
                if have >= count or series.version != version:
                    break
                day = self.market_day(market, date, priority)
                if day is None:
                    continue
                known = series.past.get(date)
                if known is None:
                    rows = self._read_day(market, symbol, source, date)
                    if rows is None:
                        if max_fetch is not None and fetched >= max_fetch:
                            break
                        fetched += 1
                        rows = self._fetch_day(market, symbol, source, day, priority)
                    if rows is None:
                        failed = True
                        break
                    with series.lock:
                        if series.version != version:
                            break
                        series.past[date] = (day, rows)
                        if source == "toss":
                            series.fails.pop("past", None)
                    have += len(_aggregate(rows, day, seconds, math.inf))
                else:
                    rows = known[1]
                empty_days = 0 if len(rows) else empty_days + 1
                if empty_days >= MAX_EMPTY_DAYS:
                    break
            if series.version != version:
                continue
            if not (failed and source == "toss" and not live):
                return
            with series.lock:
                minute = int((self._now() - CLOSE_DELAY_SEC) // 60)
                if series.source == "toss" and len(series.today) and series.miss("past", minute) < SWITCH_AFTER_FAILS:
                    return
            if self._fetch_day(market, symbol, "yahoo", day, priority) is None:
                return                                 # Yahoo 도 안 되면 받아 둔 토스 봉을 그대로 둠
            with series.lock:
                series.switch("yahoo")                 # 지난 날까지 모두 Yahoo 로 다시 받음
                series.tried = None
            self._refresh_today(market, symbol, series, priority)

    def _day_path(self, market, symbol, source, date):
        return os.path.join(self._dir, "minute", f"{market}_{symbol}_{source}_{date}.npz")

    def _read_day(self, market, symbol, source, date):
        found = self._load(self._day_path(market, symbol, source, date))
        return None if found is None else found[0]

    def _fetch_day(self, market, symbol, source, day, priority):
        """지난 거래일 하루치 1분봉. 실패하면 None. 확실한 결과만 저장합니다."""
        if source == "toss":
            collected, before, older = [], mt.to_iso(day.close_ts), False
            for _page in range(DAY_PAGES):
                got = self._toss_candles(symbol, "1m", priority, before=before)
                if got is None:
                    return None
                page, before = got
                collected += page
                older = older or any(r[0] < day.open_ts for r in page)
                if older or not before:
                    break
            rows = np.array(collected, dtype=float) if collected else _empty()
        else:
            result = self._yahoo(market, symbol, {"interval": "1m", "period1": day.open_ts, "period2": day.close_ts,
                                                  "includePrePost": "false"})
            if result is None:
                return None
            rows, older = self._yahoo_rows(result), False
        rows = self._closed_minutes(_merge(_empty(), rows), day, math.inf)
        if len(rows) or older:                          # 빈 날은 그 전 봉이 보일 때만 "없는 날"로 기억
            self._save(self._day_path(market, symbol, source, day.date), rows, market, source)
        return rows

    # ------------------------------------------------------------ 일봉
    def _toss_daily(self, symbol, market, first, priority):
        """first(현지 날짜)까지 거슬러 받은 일봉. first 가 None 이면 한 쪽만. 실패하면 None."""
        collected, before = [], None
        for _page in range(60):
            got = self._toss_candles(symbol, "1d", priority, before=before)
            if got is None:
                return None
            page, before = got
            collected += page
            if first is None or not page or not before or min(r[0] for r in page) <= first:
                break
        rows = []
        for date, *values in collected:
            day = mt.rule_day(market, date)
            stamp = day.open_ts if day else mt.at(market, date, 12)
            rows.append((stamp, *values))
        return _merge(_empty(), np.array(rows, dtype=float)) if rows else _empty()

    def _yahoo_daily(self, symbol, market, first, last):
        result = self._yahoo(market, symbol, {"interval": "1d", "period1": mt.at(market, first, 0),
                                              "period2": mt.at(market, mt.shift(last, 1), 0)})
        if result is None:
            return None
        rows = self._yahoo_rows(result)
        for row in rows:                                # 날짜마다 장 시작 시각으로 통일
            date = mt.local_date(market, row[0])
            day = mt.rule_day(market, date)
            row[0] = day.open_ts if day else mt.at(market, date, 12)
        return _merge(_empty(), rows)

    def _daily_fetch(self, source, market, symbol, first, last, priority):
        if source == "toss":
            return self._toss_daily(symbol, market, first, priority)
        return self._yahoo_daily(symbol, market, first, last)

    def daily_bars(self, market, symbol, days: int, priority=NORMAL) -> Bars:
        """전 거래일까지의 일봉 최근 days 개. 받지 못하면 빈 묶음."""
        symbol = self._symbol(market, symbol)
        days = max(1, int(days))
        found = self._daily_sync(market, symbol, days, priority)
        if found is None:
            return _to_bars(_empty(), np.zeros(0), "toss" if self._client.configured or priority <= LIVE else "yahoo")
        rows, source = found
        today = mt.local_date(market, self._now())
        rows = rows[rows[:, 0] < mt.at(market, today, 0)][-days:]
        return _to_bars(rows, _days_of(market, rows), source)

    def _daily_sync(self, market, symbol, days, priority):
        """일봉을 오늘 것으로 맞추고 (행, 출처) 를 돌려줍니다. 실패하면 None.

        그날 처음 한 번, 그것이 장 전이었으면 장이 열린 뒤 한 번 더 받습니다. 이때 수정주가가 달라진 것이 보이면
        그 종목의 저장분을 버립니다. days=None: 저장분의 가격 기준 확인만(길이는 상관없음).
        """
        today = mt.local_date(market, self._now())
        day = self.market_day(market, today, priority)
        opened = day is None or self._now() >= day.open_ts
        first = None if days is None else mt.shift(today, -(days * 7 // 5 + 30))
        if priority <= LIVE:
            sources = ["toss"]
        else:
            sources = ["toss", "yahoo"] if self._client.configured else ["yahoo"]

        def fresh(entry):
            return (entry is not None and entry["asof"] == today and (entry["opened"] or not opened)
                    and (first is None or entry["first"] <= first))

        for source in sources:
            entry = self._daily.get((market, symbol, source))
            if fresh(entry):
                return entry["rows"], source
        with self._named_lock(("daily", market, symbol)):
            for source in sources:
                entry = self._daily_entry(market, symbol, source)
                if not fresh(entry):
                    failures = self._daily_failed.setdefault((market, symbol, source), {})
                    live = priority <= LIVE
                    recent = [t for kind, t in failures.items() if kind or not live]
                    updated = None
                    if not recent or self._now() - max(recent) >= FAIL_RETRY_SEC:
                        updated = self._daily_update(market, symbol, source, entry, first, today, opened, priority)
                        if updated is None:
                            failures[live] = self._now()
                    if updated is None:
                        # 장이 열린 뒤의 두 번째 받기가 안 되면 오늘 처음 받은 것을 계속 씀
                        if entry is None or entry["asof"] != today or not (first is None or entry["first"] <= first):
                            continue
                        updated = entry
                    else:
                        failures.clear()
                    entry = updated
                self._daily[(market, symbol, source)] = entry
                return entry["rows"], source
        return None

    def _daily_path(self, market, symbol, source):
        return os.path.join(self._dir, "daily", f"{market}_{symbol}_{source}.npz")

    def _daily_entry(self, market, symbol, source):
        entry = self._daily.get((market, symbol, source))
        if entry is None:
            stored = self._load(self._daily_path(market, symbol, source))
            if stored is not None and len(stored[0]):
                rows, meta = stored
                entry = {"rows": rows, "first": meta.get("first", "9999"), "asof": meta.get("asof", ""),
                         "opened": bool(meta.get("opened"))}
        return entry

    def _daily_new(self, source, market, symbol, first, today, priority):
        """전 거래일까지. 받지 못했거나 비었으면 None."""
        if first is None and source == "yahoo":
            first = mt.shift(today, -(CHECK_DAYS * 7 // 5 + 30))
        rows = self._daily_fetch(source, market, symbol, first, today, priority)
        if rows is None:
            return None
        rows = rows[rows[:, 0] < mt.at(market, today, 0)]
        return rows if len(rows) else None

    def _daily_update(self, market, symbol, source, entry, first, today, opened, priority):
        rows, changed, kept_first = None, False, None
        if entry is not None and (first is None or entry["first"] <= first):
            old = entry["rows"]
            since = mt.local_date(market, old[max(0, len(old) - 5), 0])
            new = self._daily_new(source, market, symbol, since, today, priority)
            if new is None:
                return None
            if _basis_changed(old, new):
                changed, first = True, entry["first"]
            else:
                rows, kept_first = _merge(old, new), entry["first"]
        if rows is None:                                # 처음이거나, 더 길게 필요하거나, 가격 기준이 달라짐
            rows = self._daily_new(source, market, symbol, first, today, priority)
            if rows is None:
                return None
            kept_first = first or mt.local_date(market, rows[0, 0])
            if not changed:
                reference = entry
                for other in ("toss", "yahoo"):
                    if reference is None and other != source:
                        reference = self._daily_entry(market, symbol, other)
                changed = (self._has_saved_bars(market, symbol) if reference is None
                           else _basis_changed(reference["rows"], rows))
        if changed:
            self._drop_symbol(market, symbol)
        self._save(self._daily_path(market, symbol, source), rows, market, source, first=kept_first, asof=today,
                   opened=opened)
        return {"rows": rows, "first": kept_first, "asof": today, "opened": opened}

    def _saved_files(self, market, symbol, folder):
        try:
            names = os.listdir(os.path.join(self._dir, folder))
        except OSError:
            return []
        return [os.path.join(self._dir, folder, name) for name in names
                if name.split("_")[:2] == [market, symbol] or name.split("_")[:3] == ["hist", market, symbol]]

    def _has_saved_bars(self, market, symbol) -> bool:
        """견줄 일봉 없이 남아 있는 분봉·백테스트 저장분이 있는지."""
        return bool(self._saved_files(market, symbol, "minute")) or any(
            os.path.basename(p).startswith("hist_") for p in self._saved_files(market, symbol, "daily"))

    # ------------------------------------------------------------ 현재가·환율·배당
    def last_prices(self, symbols, priority) -> dict:
        """{종목: Quote}. 토스만 씁니다. 받지 못한 종목은 넣지 않습니다."""
        names = []
        for symbol in symbols:
            market = "KR" if isinstance(symbol, str) and symbol.strip()[:1].isdigit() else "US"
            names.append(self._symbol(market, symbol))
        names = list(dict.fromkeys(names))
        out = {}
        for i in range(0, len(names), TOSS_PAGE):
            data = self._toss("/api/v1/prices", "MARKET_DATA", priority, {"symbols": ",".join(names[i:i + TOSS_PAGE])})
            for item in data if isinstance(data, list) else []:
                try:
                    name, price = item["symbol"], _number(item["lastPrice"])
                    stamp = mt.parse_iso(item["timestamp"]) if item.get("timestamp") else 0
                except (TypeError, KeyError, ValueError, AttributeError):
                    continue
                if name in names and math.isfinite(price) and price > 0:
                    out[name] = Quote(price, stamp)
        return out

    def fx_daily(self, start, end) -> dict:
        """{날짜: 1달러의 원화}. 주말·휴일은 직전 값. 받지 못하면 HistoryError."""
        day_number(start), day_number(end)
        today = mt.local_date("KR", self._now())
        end = min(end, today)
        path = os.path.join(self._dir, "fx.npz")
        first = mt.shift(start, -10)
        with self._named_lock(("fx",)):
            stored = self._load(path)
            rows, meta = stored if stored else (_empty(), {})
            if not (meta.get("first", "9999") <= first and meta.get("last", "") >= end and meta.get("asof") == today):
                first = min(first, meta.get("first", first))
                result = self._yahoo_raw("KRW=X", {"interval": "1d", "period1": mt.at("KR", first, 0),
                                                   "period2": mt.at("KR", mt.shift(today, 1), 0)})
                new = self._yahoo_rows(result) if result is not None else _empty()
                if len(new):
                    rows = new
                    self._save(path, rows, "KR", "yahoo", first=first, last=today, asof=today)
                elif not len(rows):
                    raise HistoryError("환율", "잠시 뒤 다시 해 주세요.")
        # Yahoo 환율 일봉의 시각은 런던 자정 부근이라 12시간을 더해 날짜를 정합니다
        known = {time.strftime("%Y-%m-%d", time.gmtime(t + 12 * 3600)): float(c) for t, c in rows[:, [0, 4]]}
        out, value = {}, None
        date = min(min(known, default=start), start)
        while date <= end:
            value = known.get(date, value)
            if date >= start and value is not None:
                out[date] = value
            date = mt.shift(date, 1)
        return out

    def _events(self, market, symbol, start, end, kind):
        result = self._yahoo(market, symbol, {"interval": "1d", "period1": mt.at(market, start, 0),
                                              "period2": mt.at(market, mt.shift(end, 1), 0), "events": "div,splits"})
        if result is None:
            return None
        out = []
        try:
            for item in ((result.get("events") or {}).get(kind) or {}).values():
                out.append((mt.local_date(market, int(item["date"])), item))
        except (AttributeError, TypeError, KeyError, ValueError):
            return None
        return sorted(out, key=lambda pair: pair[0])

    def dividends(self, market, symbol, start, end) -> list:
        """[(배당락일, 1주 배당)]. 받지 못하면 HistoryError."""
        symbol = self._symbol(market, symbol)
        found = self._events(market, symbol, start, end, "dividends")
        if found is None:
            raise HistoryError(symbol, "배당 자료를 받지 못했습니다.")
        out = []
        for date, item in found:
            amount = _number(item.get("amount"))
            if start <= date <= end and math.isfinite(amount) and amount > 0:
                out.append((date, amount))
        return out

    # ------------------------------------------------------------ 액면분할·병합
    def price_adjustment(self, market, symbol, day, priority=NORMAL) -> float | None:
        """day 부터 적용된 가격 비(10대 1 분할 = 0.1). 1.0 = 조정 없음, None = 확인하지 못함."""
        symbol = self._symbol(market, symbol)
        day_number(day)
        key = (market, symbol, day)
        with self._named_lock(("adjust",) + key):
            known = self._adjust.get(key)
            split = known is not None and known[0] is not None and abs(known[0] - 1) > SPLIT_THRESHOLD
            if known and (split or self._now() - known[1] < ADJUST_RETRY_SEC):
                return known[0]
            ratio = self._toss_ratio(market, symbol, day, priority)
            if ratio is None and priority > LIVE:
                ratio = self._yahoo_ratio(market, symbol, day)
            self._adjust[key] = (ratio, self._now())
            if ratio is not None and abs(ratio - 1) > SPLIT_THRESHOLD:
                self._drop_symbol(market, symbol)
            return ratio

    def _toss_ratio(self, market, symbol, day, priority):
        before = mt.to_iso(mt.at(market, day, 0) - 1)
        closes = []
        for adjusted in (True, False):
            got = self._toss_candles(symbol, "1d", priority, count=1, before=before, adjusted=adjusted)
            if got is None or not got[0]:
                return None
            date, *values = got[0][0]
            if date >= day:
                return None
            closes.append((date, values[3]))
        if closes[0][0] != closes[1][0]:
            return None
        return closes[0][1] / closes[1][1]

    def _yahoo_ratio(self, market, symbol, day):
        result = self._yahoo(market, symbol, {"interval": "1d", "period1": mt.at(market, mt.shift(day, -10), 0),
                                              "period2": mt.at(market, mt.shift(day, 1), 0), "events": "div,splits"})
        if result is None:
            return None
        try:
            for item in ((result.get("events") or {}).get("splits") or {}).values():
                if mt.local_date(market, int(item["date"])) == day:
                    top, bottom = _number(item.get("numerator")), _number(item.get("denominator"))
                    return bottom / top if top > 0 and bottom > 0 else None
        except (AttributeError, TypeError, KeyError, ValueError):
            return None
        # 그날 일봉이 나온 뒤에만 "분할 없음"이라고 답합니다
        if any(mt.local_date(market, t) == day for t in self._yahoo_rows(result)[:, 0]):
            return 1.0
        return None

    def _drop_symbol(self, market, symbol):
        """분할 앞뒤 가격이 섞이지 않게 이 종목의 저장분과 메모리를 버립니다."""
        with self._lock:
            for key in [k for k in self._series if k[:2] == (market, symbol)]:
                del self._series[key]
            for key in [k for k in list(self._daily) if k[:2] == (market, symbol)]:
                self._daily.pop(key, None)
        for folder in ("minute", "daily"):
            for path in self._saved_files(market, symbol, folder):
                self._remove(path)

    # ------------------------------------------------------------ 백테스트용
    def history(self, market, symbol, bar, start, end, progress=None) -> HistoryRef:
        """start~end(현지 날짜, 양끝 포함)의 마감된 봉을 파일로 만듭니다. progress(0~1). 못 받으면 HistoryError."""
        symbol = self._symbol(market, symbol)
        if bar != "1d" and bar not in BAR_SECONDS:
            raise ValueError("봉은 1m, 5m, 15m, 1d 중 하나여야 합니다")
        day_number(start), day_number(end)
        today = mt.local_date(market, self._now())
        last = min(end, mt.shift(today, -1) if bar == "1d" else today)
        if start > last:
            raise HistoryError(symbol, "시작 날짜가 끝 날짜보다 뒤이거나 아직 지난 날이 없습니다.")
        age = day_number(today) - day_number(start)
        # 배당은 따로 더하므로 배당이 섞이지 않은 가격(Yahoo)이 먼저입니다. 토스 수정주가에는 큰 배당도 반영됩니다
        yahoo_first = bar == "1d" or age < YAHOO_RANGE_DAYS[bar]
        if not self._client.configured:
            order = ["yahoo"]
        else:
            order = ["yahoo", "toss"] if yahoo_first else ["toss", "yahoo"]
        folder = "daily" if bar == "1d" else "minute"
        store = os.path.join(self._dir, folder, f"hist_{market}_{symbol}_{bar}.npz")
        with self._named_lock(("history", market, symbol, bar)):
            # 분할 뒤의 옛 저장분을 버리기 위한 확인. 확인하지 못했으면 하루치 저장분은 쓰지 않고 새로 받습니다.
            # 한 번에 받아 둔 기간 자료(hist_)는 안에서 가격 기준이 같으므로 쓰되, 확인하지 못했다고 알립니다.
            checked = self._daily_sync(market, symbol, None, DOWNLOAD) is not None
            rows, source, reused = self._history_rows(store, market, symbol, bar, start, last, order, progress, checked)
            low, high = mt.at(market, start, 0), mt.at(market, mt.shift(last, 1), 0)
            rows = _between(rows, low, high)
            if not len(rows):
                raise HistoryError(symbol, "그 기간의 시세가 없습니다. 종목 코드와 기간을 확인해 주세요.")
            path = os.path.join(self._dir, folder, f"hist_{market}_{symbol}_{bar}_{start}_{last}.npz")
            if not self._save(path, rows, market, source):
                raise HistoryError(symbol, "시세 파일을 저장하지 못했습니다. 저장 공간을 확인해 주세요.")
        if progress:
            progress(1.0)
        notes = self._history_notes(market, symbol, bar, start, last, rows, source)
        if reused and not checked:
            notes.append("지금 시세를 받지 못해 전에 받아 둔 시세를 썼습니다. 그 뒤에 주식 분할이 있었다면 가격이 지금과 다릅니다.")
        return HistoryRef(market, symbol, bar, path, source, len(rows), int(rows[0, 0]), int(rows[-1, 0]), notes)

    def _history_rows(self, store, market, symbol, bar, start, last, order, progress, checked):
        """(봉, 출처, 새로 받은 봉 없이 저장분만 썼는지)."""
        stored = self._load(store)
        if stored is not None:
            rows, meta = stored
            source = meta.get("source")
            if source in order and len(rows) and meta.get("first", "9999") <= start:
                if meta.get("last", "") >= last:
                    return rows, source, True
                since = mt.local_date(market, rows[max(0, len(rows) - 5), 0])
                new = self._history_fetch(source, market, symbol, bar, since, last, progress, checked)
                if new is not None and not _differs(rows, new):
                    rows = _merge(rows, new)
                    self._save(store, rows, market, source, first=meta["first"], last=self._covered(market, bar, last))
                    return rows, source, False
            start_all = min(start, meta.get("first", start))
        else:
            start_all = start
        for source in order:
            first = start_all
            if source == "yahoo" and bar != "1d":     # Yahoo 분봉은 최근 것만 있음
                today = mt.local_date(market, self._now())
                first = max(first, mt.shift(today, 1 - YAHOO_RANGE_DAYS[bar]))
                if first > last:
                    continue
            rows = self._history_fetch(source, market, symbol, bar, first, last, progress, checked)
            if rows is not None and len(rows):
                self._save(store, rows, market, source, first=first, last=self._covered(market, bar, last))
                return rows, source, False
        raise HistoryError(symbol, "시세를 주는 곳에 연결하지 못했거나 자료가 없습니다. 잠시 뒤 다시 해 주세요.")

    def _covered(self, market, bar, last):
        """저장분이 다 담은 마지막 날. 오늘 분봉은 아직 다 끝나지 않았습니다."""
        today = mt.local_date(market, self._now())
        return mt.shift(last, -1) if bar != "1d" and last >= today else last

    def _history_fetch(self, source, market, symbol, bar, first, last, progress, checked):
        """실패하면 None. checked=False 면 하루치 저장분을 쓰지 않습니다(가격 기준을 확인하지 못함)."""
        if bar == "1d":
            rows = self._daily_fetch(source, market, symbol, first, last, DOWNLOAD)
            return None if rows is None else _between(rows, mt.at(market, first, 0), mt.at(market, mt.shift(last, 1), 0))
        seconds, now = BAR_SECONDS[bar], self._now()
        parts, total = [], day_number(last) - day_number(first) + 1
        if source == "yahoo":
            date = first
            while date <= last:
                until = min(last, mt.shift(date, YAHOO_CHUNK_DAYS[bar] - 1))
                result = self._yahoo(market, symbol, {"interval": bar, "period1": mt.at(market, date, 0),
                                                      "period2": int(min(now, mt.at(market, mt.shift(until, 1), 0))),
                                                      "includePrePost": "false"})
                if result is None:
                    return None
                parts.append(self._yahoo_rows(result))
                date = mt.shift(until, 1)
                if progress:
                    progress(min(0.99, (day_number(date) - day_number(first)) / total))
            return self._history_regular(market, _merge(_empty(), np.concatenate(parts + [_empty()])), seconds, now)
        date = first
        while date <= last:
            day = self.market_day(market, date, DOWNLOAD)
            if day is not None and day.open_ts < now:
                if now >= day.close_ts + AFTER_CLOSE_SEC:
                    rows = self._read_day(market, symbol, source, date) if checked else None
                    if rows is None:
                        rows = self._fetch_day(market, symbol, source, day, DOWNLOAD)
                    if rows is None:
                        return None
                    parts.append(_aggregate(self._clean(market, rows), day, seconds, math.inf))
            if progress:
                progress(min(0.99, (day_number(date) - day_number(first) + 1) / total))
            date = mt.shift(date, 1)
        return np.concatenate(parts + [_empty()])

    def _history_day(self, market, date, state) -> MarketDay | None:
        """백테스트용 장 운영. 한 번 받지 못하면 그 작업(state)에서는 더 묻지 않습니다."""
        day = self.market_day(market, date, DOWNLOAD, fetch=not state)
        if day is not None and day.source == "rule":
            state.append(date)
        return day

    def _history_regular(self, market, rows, seconds, now):
        """Yahoo 분봉: 정규장, 거래가 있고, 끝난 봉만."""
        keep, days, state = [], {}, []
        for i, row in enumerate(rows):
            date = mt.local_date(market, row[0])
            if date not in days:
                days[date] = self._history_day(market, date, state)
            day = days[date]
            if (day and day.open_ts <= row[0] < day.close_ts and row[5] > 0 and (row[0] - day.open_ts) % seconds == 0
                    and min(row[0] + seconds, day.close_ts) + CLOSE_DELAY_SEC <= now):
                keep.append(i)
        return self._clean(market, rows[keep])

    def _history_notes(self, market, symbol, bar, start, last, rows, source):
        notes = [f"시세 출처: {'토스' if source == 'toss' else 'Yahoo'}"]
        first_date, last_date = mt.local_date(market, rows[0, 0]), mt.local_date(market, rows[-1, 0])
        if day_number(first_date) - day_number(start) > 7:
            notes.append(f"{symbol}: {first_date}부터의 시세만 있습니다.")
        missing = []
        if bar == "1d":
            previous = None
            for stamp in rows[:, 0]:
                date = mt.local_date(market, stamp)
                if previous and day_number(date) - day_number(previous) > 10:
                    notes.append(f"{previous}~{date} 사이의 시세가 없어 뺐습니다.")
                previous = date
        else:
            have = {mt.local_date(market, t) for t in rows[:, 0]}
            date, state = first_date, []
            while date <= last_date:
                if date not in have and self._history_day(market, date, state) is not None:
                    missing.append(date)
                date = mt.shift(date, 1)
        notes += [f"{d}: 시세가 없어 뺐습니다(휴장일일 수 있습니다)." for d in missing[:5]]
        if len(missing) > 5:
            notes.append(f"그 밖에 {len(missing) - 5}일도 시세가 없어 뺐습니다.")
        return notes

    # ------------------------------------------------------------ 종목 검색
    def search_symbols(self, market, query, limit=20) -> list | None:
        """[{symbol,name,type}]. 코드나 이름이 똑같은 것 → 앞부분이 같은 것 → 이름에 들어 있는 것, 짧은 이름부터.
        목록을 받지 못했으면(토스 키가 없음 등) None."""
        if market not in MARKETS:
            raise ValueError("시장은 US 또는 KR 이어야 합니다")
        text = str(query).strip().casefold()
        if not text:
            return []
        items = self._symbol_list(market)
        if not items:
            return None
        ranked = []
        for item in items:
            code, name = item["symbol"].casefold(), item["name"].casefold()
            rank = (0 if text in (code, name) else 1 if code.startswith(text) or name.startswith(text)
                    else 2 if text in name else None)
            if rank is not None:
                ranked.append((rank, len(name), item["symbol"], item))
        return [dict(row[3]) for row in sorted(ranked, key=lambda x: x[:3])[:max(0, int(limit))]]

    def _symbol_list(self, market):
        today = mt.local_date("KR", self._now())
        with self._named_lock(("symbols", market)):
            saved = self._symbols.get(market) or self._read_json(f"symbols_{market}.json") or {}
            self._symbols[market] = saved
            items = saved.get("items") or []
            if saved.get("day") == today:
                return items
            waiting = self._now() - self._symbols_failed.get(market, -math.inf) < FAIL_RETRY_SEC
            try:
                recent = bool(items) and day_number(today) - day_number(saved["day"]) <= SYMBOLS_KEEP_DAYS
            except (KeyError, TypeError, ValueError):
                recent = False
            if waiting or market in self._symbols_busy:
                return items
            if not recent:
                self._refresh_symbols(market, today)
                return self._symbols[market].get("items") or []
            self._symbols_busy.add(market)

        def work():
            try:
                self._refresh_symbols(market, today)
            finally:
                self._symbols_busy.discard(market)

        threading.Thread(target=work, daemon=True).start()
        return items

    def _refresh_symbols(self, market, today):
        items = []
        for exchange in STOCK_MARKETS[market]:
            data = self._toss("/api/v1/stocks/all", "STOCK_ALL", NORMAL, {"market": exchange})
            if not isinstance(data, list):
                self._symbols_failed[market] = self._now()
                return
            for item in data[:20000]:
                if (isinstance(item, dict) and isinstance(item.get("symbol"), str)
                        and isinstance(item.get("name"), str) and item.get("securityType") != "STOCK_WARRANTS"):
                    items.append({"symbol": item["symbol"], "name": item["name"],
                                  "type": str(item.get("securityType", ""))})
        saved = {"day": today, "items": items}
        self._symbols[market] = saved
        self._write_json(f"symbols_{market}.json", saved)

    # ------------------------------------------------------------ 파일
    def _read_json(self, name):
        path = os.path.join(self._dir, name)
        try:
            return storage.read_json(path)
        except (storage.CorruptFileError, OSError):
            self._remove(path)                    # 캐시는 버리고 다시 받음
            return None

    def _write_json(self, name, data):
        path = os.path.join(self._dir, name)
        before = self._file_size(path)
        try:
            storage.write_json(path, data)
        except OSError as e:
            logger.warning(f"[시세] 저장 실패({type(e).__name__})")
            return
        self._trim(path, before)

    @staticmethod
    def _file_size(path) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    @staticmethod
    def _remove(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _load(self, path):
        """(행, 부가정보). 없거나 깨졌으면 None (깨진 파일은 지움)."""
        try:
            with np.load(path, allow_pickle=False) as z:
                rows = np.column_stack([z[k].astype(np.float64) for k in ROW_NAMES])
                meta = json.loads(str(z["meta"])) if "meta" in z.files else {}
            if not isinstance(meta, dict) or not np.all(np.isfinite(rows)):
                raise ValueError("캐시 모양이 다름")
        except FileNotFoundError:
            return None
        except Exception as e:
            logger.info(f"[시세] 깨진 캐시를 버림 ({type(e).__name__})")
            self._remove(path)
            return None
        try:
            os.utime(path)                        # 최근에 쓴 파일로 표시
        except OSError:
            pass
        return rows, meta

    def _save(self, path, rows, market, source, **meta) -> bool:
        """원자적으로 저장. 실패해도 시세는 그대로 씁니다."""
        tmp, before = None, self._file_size(path)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            arrays = {k: rows[:, i] for i, k in enumerate(ROW_NAMES)}
            arrays["t"] = rows[:, 0].astype(np.int64)
            fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=os.path.dirname(path))
            with os.fdopen(fd, "wb") as f:
                np.savez(f, day=_days_of(market, rows), meta=np.array(json.dumps({"source": source, **meta})), **arrays)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            logger.warning(f"[시세] 저장 실패({type(e).__name__})")
            if tmp:
                self._remove(tmp)
            return False
        self._trim(path, before)
        return True

    def _trim(self, keep, before):
        """전체 상한을 넘으면 오래 쓰지 않은 파일부터 지웁니다(작업 폴더 jobs/ 는 세지 않음).
        크기의 합은 메모리에 두고, 처음과 상한을 넘었을 때만 폴더를 훑습니다. 지운 파일은 다음에 훑을 때 반영됩니다."""
        with self._named_lock(("trim",)):
            if self._size is not None:
                self._size += self._file_size(keep) - before
                if self._size <= self._max_cache:
                    return
            files = []
            for folder in (self._dir, os.path.join(self._dir, "daily"), os.path.join(self._dir, "minute")):
                try:
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            if entry.is_file(follow_symlinks=False):
                                info = entry.stat()
                                files.append((info.st_mtime, info.st_size, entry.path))
                except OSError:
                    continue
            total = sum(size for _m, size, _p in files)
            if total > self._max_cache:
                for _mtime, size, path in sorted(files):
                    if path == keep or path.endswith(".tmp"):
                        continue
                    self._remove(path)
                    total -= size
                    if total <= self._max_cache * 0.9:
                        break
            self._size = total


_market_data = None
_market_data_lock = threading.Lock()


def get_market_data() -> MarketData:
    """프로세스에 하나."""
    global _market_data
    with _market_data_lock:
        if _market_data is None:
            _market_data = MarketData()
        return _market_data
