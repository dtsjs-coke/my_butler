"""
시세 저장소(core/trading/market_data.py, market_time.py) 검증 — 가짜 토스·가짜 Yahoo 만 씁니다. 설계 8.2장

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_market_data.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import date, timedelta

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import test_trading_engine as h  # noqa: E402  (소켓 차단, 운영 data/ 해시)
import numpy as np  # noqa: E402
import requests  # noqa: E402


def _blocked_request(self, method, url, *a, **kw):
    h.NET_ATTEMPTS.append(str(url).split("?")[0])
    raise RuntimeError("테스트: 네트워크 금지")


requests.sessions.Session.request = _blocked_request

from core.trading import market_data as md  # noqa: E402
from core.trading import market_time as mt  # noqa: E402
from core.trading.toss_client import LIVE, NORMAL, TossClient  # noqa: E402

check, raises = h.check, h.raises
TEMP = tempfile.mkdtemp(prefix="trading_market_test_")

HOLIDAYS = {"US": {"2026-11-26"}, "KR": set()}
HALF_DAYS = {"US": {"2026-11-27": 13}, "KR": {}}
LATE_DAYS = {"US": {}, "KR": {"2026-11-19": ((10, 0), (16, 30))}}     # 늦게 열고 늦게 닫는 날


def weekdays(start, end):
    d, last = date.fromisoformat(start), date.fromisoformat(end)
    while d <= last:
        if d.weekday() < 5:
            yield d.isoformat()
        d += timedelta(days=1)


def session(market, day):
    """가짜 시장의 (개장, 마감). 휴장이면 None."""
    if mt.is_weekend(day) or day in HOLIDAYS[market]:
        return None
    base = mt.rule_day(market, day)
    late = LATE_DAYS[market].get(day)
    if late:
        return mt.at(market, day, *late[0]), mt.at(market, day, *late[1])
    half = HALF_DAYS[market].get(day)
    return base.open_ts, mt.at(market, day, half) if half else base.close_ts


def price(ts):
    return 100.0 + (ts // 60 % 7) * 0.1


def minute_row(ts, volume=10.0):
    p = price(ts)
    return [ts, p, p + 0.05, p - 0.05, p, volume]


class Clock:
    def __init__(self, ts):
        self.ts = ts

    def __call__(self):
        return self.ts


class Resp:
    def __init__(self, status, payload):
        self.status_code, self.payload, self.headers = status, payload, {}

    def json(self):
        return self.payload


class FakeToss:
    """1분봉은 정규장 앞 30분(장 전)부터 만들어 정규장 필터를 함께 확인합니다."""

    def __init__(self, clock, market="US"):
        self.clock, self.market = clock, market
        self.calls, self.fail, self.delay = [], False, 0.0
        self.special = {}           # (종목, 시작 시각) → 행 [t,o,h,l,c,v] 또는 None(봉 없음)
        self.daily = {}             # (종목, adjusted) → [(날짜, 종가)]
        self.lock = threading.Lock()
        self.scale = 1.0            # 모든 가격에 곱함(수정주가가 바뀐 것을 흉내)
        self.fail_daily = False     # 일봉만 실패

    def count(self, part="candles", interval=None):
        return sum(1 for path, p in self.calls if part in path and (interval is None or p.get("interval") == interval))

    def minutes(self, symbol, end_ts, count):
        out, day = [], mt.local_date(self.market, end_ts)
        for _ in range(60):
            found = session(self.market, day)
            if found:
                opened, closed = found
                extra = 1 if self.market == "KR" else 0       # 국내는 15:30 단일가 봉
                last = min(closed + extra * 60, int(min(end_ts, self.clock.ts + 60))) // 60 * 60
                t = last - 60
                while t >= opened - 1800 and len(out) < count:
                    row = self.special.get((symbol, t), minute_row(t))
                    if row is not None:
                        out.append(row)
                    t -= 60
            if len(out) >= count:
                break
            day = mt.shift(day, -1)
        return out

    def __call__(self, method, url, headers=None, params=None, json=None, data=None, timeout=None):
        if url.endswith("/oauth2/token"):
            return Resp(200, {"access_token": "tok", "expires_in": 86400})
        path = url.split(".com")[1]
        with self.lock:
            self.calls.append((path, dict(params or {})))
        time.sleep(self.delay)
        if self.fail or (self.fail_daily and (params or {}).get("interval") == "1d"):
            return Resp(500, {"error": {"code": "internal-error"}})
        return Resp(200, {"result": self.route(path, params)})

    def route(self, path, p):
        if path == "/api/v1/candles":
            end = mt.parse_iso(p["before"]) if p.get("before") else int(self.clock.ts) + 60
            if p["interval"] == "1d":
                closes = self.daily.get((p["symbol"], p["adjusted"]))
                if closes is None:                  # 정해 두지 않았으면 오늘 전까지의 평일 종가 50
                    today = mt.local_date(self.market, self.clock.ts)
                    closes = [(d, 50.0 * self.scale) for d in weekdays(mt.shift(today, -300), mt.shift(today, -1))]
                limit = mt.local_date(self.market, end)
                rows = [(d, c) for d, c in sorted(closes, reverse=True) if d <= limit][:p["count"]]
                candles = [{"timestamp": d + "T00:00:00-05:00", "openPrice": str(c), "highPrice": str(c),
                            "lowPrice": str(c), "closePrice": str(c), "volume": "1000"} for d, c in rows]
                return {"candles": candles, "nextBefore": None}
            rows = self.minutes(p["symbol"], end, p["count"] + 1)
            more, rows = len(rows) > p["count"], rows[:p["count"]]
            k = self.scale
            def text(value):
                return str(value if k == 1.0 else value * k)

            candles = [{"timestamp": mt.to_iso(r[0] + 60), "openPrice": text(r[1]), "highPrice": text(r[2]),
                        "lowPrice": text(r[3]), "closePrice": text(r[4]), "volume": str(r[5]), "newField": "x"}
                       for r in rows]
            return {"candles": candles, "nextBefore": mt.to_iso(rows[-1][0]) if more else None}
        if path.startswith("/api/v1/market-calendar/"):
            market = path.rsplit("/", 1)[1]

            def info(day):
                found = session(market, day)
                regular = {"startTime": mt.to_iso(found[0]), "endTime": mt.to_iso(found[1])} if found else None
                return ({"date": day, "regularMarket": regular} if market == "US"
                        else {"date": day, "integrated": {"regularMarket": regular} if regular else None})

            def step(day, direction):
                day = mt.shift(day, direction)
                while not session(market, day):
                    day = mt.shift(day, direction)
                return day

            return {"today": info(p["date"]), "previousBusinessDay": info(step(p["date"], -1)),
                    "nextBusinessDay": info(step(p["date"], 1))}
        if path == "/api/v1/prices":
            return [{"symbol": s, "timestamp": mt.to_iso(self.clock.ts), "lastPrice": "101.5", "currency": "USD"}
                    for s in p["symbols"].split(",")]
        if path == "/api/v1/stocks/all":
            if p["market"] != "NASDAQ":
                return []
            return [{"symbol": "AAA", "name": "예시전자", "securityType": "STOCK"},
                    {"symbol": "BBB", "name": "큰예시화학", "securityType": "NEW_KIND", "extra": 1},
                    {"symbol": "CCC", "name": "예시워런트", "securityType": "STOCK_WARRANTS"}]
        raise AssertionError(path)


class FakeYahoo:
    def __init__(self, clock, market="US"):
        self.clock, self.market = clock, market
        self.calls, self.fail, self.splits, self.volume = [], False, {}, 77.0
        self.daily_scale = 1.0
        self.only_suffix = None

    def __call__(self, url, params):
        name = url.rsplit("/", 1)[1]
        self.calls.append((name, params))
        if self.fail or (self.only_suffix and not name.endswith(self.only_suffix)):
            return 404, b"{}"
        start, end, interval = params["period1"], params["period2"], params["interval"]
        rows, day = [], mt.local_date(self.market, start)
        while day <= mt.local_date(self.market, end):
            if interval == "1d" or session(self.market, day):
                if interval == "1d":
                    if not mt.is_weekend(day):
                        c = (1300.0 if name == "KRW=X" else 50.0) * self.daily_scale
                        stamp = mt.at(self.market, day, 9, 30) if name != "KRW=X" else mt.at("KR", day, 9) - 36000
                        rows.append([stamp, c, c, c, c, 1000])
                else:
                    opened, closed = session(self.market, day)
                    step = {"1m": 60, "5m": 300, "15m": 900}[interval]
                    for t in range(opened, closed, step):
                        if start <= t < end and t <= self.clock.ts:
                            rows.append(minute_row(t, self.volume))
            day = mt.shift(day, 1)
        result = {"timestamp": [r[0] for r in rows], "indicators": {"quote": [{
            k: [r[i] for r in rows] for i, k in enumerate(("open", "high", "low", "close", "volume"), 1)}],
            "adjclose": [{"adjclose": [1.0] * len(rows)}]}}
        if self.splits:
            result["events"] = {"splits": {str(mt.at(self.market, d, 9, 30)): {
                "date": mt.at(self.market, d, 9, 30), "numerator": n, "denominator": m}
                for d, (n, m) in self.splits.items()}}
        return 200, json.dumps({"chart": {"result": [result]}}).encode()


def make(now_ts, market="US", configured=True, folder=None, **kw):
    clock = Clock(now_ts)
    toss, yahoo = FakeToss(clock, market), FakeYahoo(clock, market)
    client = TossClient(transport=toss, rates={name: 100000 for name in
                        ("AUTH", "MARKET_DATA", "MARKET_DATA_CHART", "MARKET_INFO", "STOCK_ALL", "STOCK")})
    if configured:
        client.configure("id", "secret", "1")
    data = md.MarketData(client=client, yahoo_get=yahoo, cache_dir=folder or tempfile.mkdtemp(dir=TEMP), now=clock, **kw)
    return data, toss, yahoo, clock


def et(day, hour, minute=0, second=0):
    return mt.at("US", day, hour, minute) + second


def test_time():
    """시각: 서머타임이 바뀌는 주, 국내 단일가, 휴장·반일장"""
    check("3월 서머타임 앞뒤", mt.rule_day("US", "2026-03-06").open_ts % 86400 == 52200
          and mt.rule_day("US", "2026-03-09").open_ts % 86400 == 48600)
    check("11월 서머타임 앞뒤", mt.rule_day("US", "2026-10-30").open_ts % 86400 == 48600
          and mt.rule_day("US", "2026-11-02").open_ts % 86400 == 52200)
    from datetime import date as d
    from core.vwap.session import us_is_dst_on_date
    days = [d(2020, 1, 1) + timedelta(days=i) for i in range(4000)]
    check("서머타임 판정이 옛 코드와 같음", all(mt.us_is_dst(x) == us_is_dst_on_date(x) for x in days))
    kr = mt.rule_day("KR", "2026-12-01")
    check("국내 연속 거래는 10분 먼저 끝남", kr.trade_end_ts == kr.close_ts - 600)
    data, toss, _y, _c = make(et("2026-12-01", 12))
    check("휴장은 None", data.market_day("US", "2026-11-26") is None)
    half = data.market_day("US", "2026-11-27")
    check("반일장", half.source == "toss" and half.close_ts == et("2026-11-27", 13) == half.trade_end_ts)
    calls = toss.count("calendar")
    data.market_day("US", "2026-11-25")
    check("앞뒤 영업일은 다시 묻지 않음", toss.count("calendar") == calls)
    off, toss, _y, _c = make(et("2026-12-01", 12), configured=False)
    check("키가 없으면 규칙", off.market_day("US", "2026-12-01").source == "rule" and not toss.calls)


def test_minutes():
    """1분봉: 끝 → 시작 시각, 쪽 넘기기와 겹침, 끝나지 않은 봉, 정규장만"""
    now = et("2026-12-01", 15, 0, 3)
    data, toss, _y, clock = make(now)
    bars = data.minute_bars("US", ["AAA"], 0, NORMAL)["AAA"]
    opened = et("2026-12-01", 9, 30)
    check("첫 봉은 장 시작 시각", bars.t[0] == opened, str(bars.t[:2]))
    check("마지막 봉은 마감된 것", bars.t[-1] == et("2026-12-01", 14, 59))
    check("겹침 없이 1분 간격", len(bars.t) == 330 and np.all(np.diff(bars.t) == 60), str(len(bars.t)))
    check("2쪽으로 받음", toss.count() == 2, str(toss.count()))
    data.minute_bars("US", ["AAA"], 0, NORMAL)
    check("같은 분에는 다시 묻지 않음", toss.count() == 2)
    clock.ts += 59
    data.minute_bars("US", ["AAA"], 0, NORMAL)
    check("3초가 지나기 전에는 새 분이 아님", toss.count() == 2)
    clock.ts += 1
    bars = data.minute_bars("US", ["AAA"], et("2026-12-01", 14, 59), NORMAL)["AAA"]
    check("새 분에는 한 번, since 이후만", toss.count() == 3 and list(bars.t) == [et("2026-12-01", 14, 59), et("2026-12-01", 15)])
    check("다음 호출은 적은 수만", toss.calls[-1][1]["count"] < 20, str(toss.calls[-1]))


def test_aggregate():
    """판단 봉: 5·15분 합치기(빈 분, 장 시작 칸, 단일가), 끝나지 않은 칸"""
    day = "2026-12-01"
    opened = et(day, 9, 30)
    data, toss, _y, _c = make(et(day, 10, 7, 30))
    for i in range(5, 10):
        toss.special[("AAA", opened + i * 60)] = None
    toss.special[("AAA", opened + 11 * 60)] = [opened + 660, 100, 103, 99, 101, 5]
    bars = data.decision_bars("US", "AAA", "5m", 7, max_fetch=0)
    check("장 시작이 0분, 빈 칸은 만들지 않고 끝난 칸까지",
          list((bars.t - opened) // 60) == [0, 10, 15, 20, 25, 30], str((bars.t - opened) // 60))
    check("고가·저가·거래량", bars.h[1] == 103 and bars.l[1] == 99 and bars.v[1] == 45, f"{bars.h[1]} {bars.l[1]} {bars.v[1]}")
    check("15분", list((data.decision_bars("US", "AAA", "15m", 9, max_fetch=0).t - opened) // 60) == [0, 15])

    kr_open = mt.at("KR", day, 9)
    data, toss, _y, _c = make(mt.at("KR", day, 16), market="KR")
    toss.special[("000001", kr_open + 390 * 60)] = [kr_open + 390 * 60, 500, 500, 500, 500, 999]
    bars = data.decision_bars("KR", "000001", "15m", 30, max_fetch=0)
    check("국내 15:30 단일가 봉은 뺌", bars.h.max() < 200 and bars.t[-1] == kr_open + 375 * 60,
          f"{bars.h.max()} {(bars.t[-1] - kr_open) // 60}")


def test_no_trade():
    """거래 없는 분: 국내(거래량 0 봉)와 미국(봉 없음)이 같은 판단 봉"""
    day, out = "2026-12-01", {}
    for market, symbol in (("US", "AAA"), ("KR", "000001")):
        opened = mt.rule_day(market, day).open_ts
        data, toss, _y, _c = make(opened + 3603, market=market)
        for i in (0, 7, 8, 9, 10, 11, 12, 13, 14, 29):
            toss.special[(symbol, opened + i * 60)] = (None if market == "US"
                                                       else [opened + i * 60, 90, 90, 90, 90, 0])
        bars = data.decision_bars(market, symbol, "5m", 12, max_fetch=0)
        minutes = data.minute_bars(market, [symbol], 0, NORMAL)[symbol]
        out[market] = bars
        check(f"{market} 마지막 거래 시각", md.last_trade_ts(minutes) == opened + 59 * 60)
    us, kr = out["US"], out["KR"]
    opened_us, opened_kr = mt.rule_day("US", day).open_ts, mt.rule_day("KR", day).open_ts
    check("같은 칸", list(us.t - opened_us) == list(kr.t - opened_kr))
    check("거래 없는 분은 고가·저가에 영향 없음", us.l.min() > 99 and kr.l.min() > 99 and np.all(us.v == kr.v))


def test_source():
    """출처 섞지 않기(지난 거래일까지), 실거래는 토스만, 같은 날 되돌리지 않음"""
    day = "2026-12-01"
    data, toss, yahoo, clock = make(et(day, 10))
    bars = data.decision_bars("US", "AAA", "5m", 100)
    check("처음은 토스", bars.source == "toss" and set(bars.v) == {50.0})
    toss.fail, clock.ts = True, clock.ts + 300
    live = data.minute_bars("US", ["AAA"], 0, LIVE)
    check("실거래는 Yahoo 로 넘어가지 않고 실패", live == {} and not yahoo.calls)
    check("1분째는 받아 둔 토스 봉", data.decision_bars("US", "AAA", "5m", 100).source == "toss" and not yahoo.calls)
    clock.ts += 60
    check("2분째도 토스", data.decision_bars("US", "AAA", "5m", 100).source == "toss" and not yahoo.calls)
    clock.ts += 60
    bars = data.decision_bars("US", "AAA", "5m", 100)
    check("지난 날까지 모두 Yahoo", bars.source == "yahoo" and set(bars.v) == {385.0} and len(bars.t) == 100,
          f"{bars.source} {set(bars.v)} {len(bars.t)}")
    toss.fail, clock.ts = False, clock.ts + 300
    check("같은 날 되돌리지 않음", data.decision_bars("US", "AAA", "5m", 100).source == "yahoo")
    live = data.minute_bars("US", ["AAA"], 0, LIVE)["AAA"]
    check("실거래는 따로 토스 묶음", live.source == "toss" and set(live.v) == {10.0})
    check("실거래 판단 봉도 토스만", set(data.decision_bars("US", "AAA", "5m", 100, priority=LIVE).v) == {50.0})
    clock.ts = et("2026-12-02", 10)
    check("다음 날은 다시 토스", data.decision_bars("US", "AAA", "5m", 100).source == "toss")

    data, toss, yahoo, _c = make(et(day, 10), configured=False)
    check("키가 없으면 Yahoo", data.decision_bars("US", "BRK-B", "5m", 30).source == "yahoo"
          and yahoo.calls[0][0] == "BRK-B" and not toss.calls)
    check("실거래는 키가 없으면 빈 결과", data.minute_bars("US", ["AAA"], 0, LIVE) == {}
          and len(data.decision_bars("US", "AAA", "5m", 30, priority=LIVE).t) == 0)
    data, _t, yahoo, _c = make(mt.at("KR", day, 10), market="KR", configured=False)
    yahoo.only_suffix = ".KQ"
    data.minute_bars("KR", ["000001"], 0, NORMAL)
    check("국내 .KS 실패 뒤 .KQ", [n for n, _p in yahoo.calls] == ["000001.KS", "000001.KQ"])


def test_past_days():
    """지난 거래일: 15분봉 400개 호출 32번 이하, 다시 켜면 새 거래일만"""
    folder = tempfile.mkdtemp(dir=TEMP)
    data, toss, _y, _c = make(et("2026-12-01", 8), folder=folder)
    bars = data.decision_bars("US", "AAA", "15m", 400)
    check("400개", len(bars.t) == 400 and np.all(np.diff(bars.t) > 0), str(len(bars.t)))
    check("호출 32번 이하(일봉 확인 1번 따로)", toss.count(interval="1m") <= 32 and toss.count(interval="1d") == 1,
          str(toss.count()))
    print(f"    15분봉 400개: 봉 호출 {toss.count()}번, 장 운영 호출 {toss.count('calendar')}번(일봉 확인 포함)")
    data, toss, _y, _c = make(et("2026-12-01", 8), folder=folder)
    check("다시 켜면 저장분만", len(data.decision_bars("US", "AAA", "15m", 400).t) == 400 and toss.count() == 0,
          str(toss.count()))
    data, toss, _y, _c = make(et("2026-12-02", 8), folder=folder)
    data.decision_bars("US", "AAA", "15m", 400)
    check("다음 날은 새 거래일 2번(일봉 확인 1번)", toss.count(interval="1m") == 2 and toss.count(interval="1d") == 1,
          f'{toss.count(interval="1m")} {toss.count(interval="1d")}')

    data, toss, _y, _c = make(et("2026-12-01", 8))
    first = data.decision_bars("US", "AAA", "15m", 400, max_fetch=2)
    check("나눠 채워도 받은 만큼 씀", len(first.t) == 40 and toss.count(interval="1m") == 4,
          f'{len(first.t)} {toss.count(interval="1m")}')


def test_coalesce():
    """같은 요청 합치기 (스레드 10개)"""
    data, toss, _y, _c = make(et("2026-12-01", 10, 0, 3))
    toss.delay = 0.05
    out, gate = [], threading.Barrier(10)

    def work():
        gate.wait()
        out.append(len(data.minute_bars("US", ["AAA"], 0, NORMAL)["AAA"].t))

    threads = [threading.Thread(target=work) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("요청은 한 번분(1쪽)", toss.count() == 1 and out == [30] * 10, f"{toss.count()} {out}")


def test_values():
    """튀는 값 자르기, 이상한 값 버리기, 현재가·종목 검색·형식 검사"""
    day = "2026-12-01"
    opened = et(day, 9, 30)
    data, toss, _y, _c = make(et(day, 9, 40, 3))
    toss.special[("AAA", opened + 60)] = [opened + 60, 100, 150, 50, 100, 10]
    toss.special[("AAA", opened + 120)] = [opened + 120, 100, 90, 95, 92, 10]      # 고가 < 저가
    toss.special[("AAA", opened + 180)] = [opened + 180, "nan", 101, 99, 100, 10]
    toss.special[("AAA", opened + 240)] = [opened + 240, 100, 101, 0, 100, 10]
    bars = data.minute_bars("US", ["AAA"], 0, NORMAL)["AAA"]
    check("이상한 봉 3개를 버리고 셈", len(bars.t) == 7 and data.dropped == 3, f"{len(bars.t)} {data.dropped}")
    check("고가·저가를 범위 끝으로", bars.h[1] < 101 and bars.l[1] > 99 and data.clipped == 2, f"{bars.h[1]} {data.clipped}")
    quotes = data.last_prices(["AAA", "BRK-B"], NORMAL)
    check("현재가", quotes["BRK.B"].price == 101.5 and quotes["AAA"].ts == int(data._now()))
    check("이름 앞부분 → 이름 포함, 워런트 제외", [i["symbol"] for i in data.search_symbols("US", "예시")] == ["AAA", "BBB"])
    check("정확한 코드", data.search_symbols("US", "bbb")[0]["symbol"] == "BBB")
    check("코드 앞 글자로도 찾음, 없으면 빈 목록", [i["symbol"] for i in data.search_symbols("US", "aa")] == ["AAA"]
          and data.search_symbols("US", "zz") == [])
    nokey, _t, _y, _c = make(et(day, 9, 40, 3))
    nokey._symbols_failed["US"] = nokey._now()
    check("목록을 받지 못했으면 빈 목록이 아니라 None", nokey.search_symbols("US", "aa") is None)
    calls = toss.count("stocks")
    data.search_symbols("US", "A")
    check("목록은 하루 한 번", toss.count("stocks") == calls == 4)
    bad = ["../x", "A/B", "AAAAAAA", ""]
    check("형식이 틀린 종목 거부", all(raises(ValueError, lambda s=s: data.decision_bars("US", s, "5m", 10)) for s in bad))


def test_adjustment():
    """액면분할·병합 비율"""
    day, prev = "2026-12-01", "2026-11-30"
    data, toss, yahoo, clock = make(et(day, 8))
    data.decision_bars("US", "AAA", "5m", 30)
    minute_dir = os.path.join(data._dir, "minute")
    check("저장분 있음", bool(os.listdir(minute_dir)))
    for symbol, adjusted in (("AAA", 10.0), ("BBB", 1000.0), ("CCC", 100.0)):
        toss.daily[(symbol, "true")] = [(prev, adjusted)]
        toss.daily[(symbol, "false")] = [(prev, 100.0)]
    check("10대 1 분할 = 0.1", abs(data.price_adjustment("US", "AAA", day) - 0.1) < 1e-9)
    check("분할이면 1분봉 저장분을 버림", not os.listdir(minute_dir))
    check("1대 10 병합 = 10", abs(data.price_adjustment("US", "BBB", day) - 10) < 1e-9)
    check("조정 없음 = 1", data.price_adjustment("US", "CCC", day) == 1.0)
    calls = toss.count(interval="1d")
    data.price_adjustment("US", "CCC", day)
    check("같은 날은 한 번만", toss.count(interval="1d") == calls)
    toss.daily[("DDD", "true")] = toss.daily[("DDD", "false")] = []     # 토스에는 일봉이 없어 Yahoo 로 확인
    toss.fail, yahoo.fail = True, True
    check("확인 실패 = None", data.price_adjustment("US", "DDD", day) is None)
    calls = len(toss.calls)
    data.price_adjustment("US", "DDD", day)
    check("None 은 5분 안에는 다시 묻지 않음", len(toss.calls) == calls)
    toss.fail, yahoo.fail, clock.ts = False, False, clock.ts + 301
    yahoo.splits = {day: (10, 1)}
    check("5분 뒤 다시 물음 (Yahoo 분모/분자)", abs(data.price_adjustment("US", "DDD", day) - 0.1) < 1e-9)


def test_daily_and_history():
    """일봉·백테스트 파일: 전 거래일까지, 호출 횟수, 수정주가 변경 감지, 환율·배당"""
    data, toss, yahoo, clock = make(et("2026-12-01", 12))
    ref = data.history("US", "AAA", "1d", "1996-12-01", "2026-12-01")
    bars = ref.bars()
    check("30년 일봉을 1번에(일봉 확인 1번 따로)", len(yahoo.calls) == 1 and toss.count() == 1,
          f"{len(yahoo.calls)} {toss.count()}")
    print(f"    30년 일봉: Yahoo 호출 {len(yahoo.calls)}번, 봉 {ref.count}개")
    check("adjclose 를 쓰지 않음, 오늘 제외", set(bars.c) == {50.0} and ref.source == "yahoo"
          and mt.local_date("US", ref.last_ts) == "2026-11-30")
    data.history("US", "AAA", "1d", "1996-12-01", "2026-12-01")
    check("같은 기간은 다시 받지 않음", len(yahoo.calls) == 1)
    clock.ts = et("2026-12-03", 12)
    data.history("US", "AAA", "1d", "1996-12-01", "2026-12-03")
    check("새 기간만 이어 받음", len(yahoo.calls) == 2 and yahoo.calls[-1][1]["period1"] > mt.at("US", "2026-11-01", 0))
    old = "전에 받아 둔 시세를 썼습니다"
    check("시세를 확인했으면 안내가 없음", not [n for n in ref.notes if old in n], str(ref.notes))
    clock.ts, toss.fail, yahoo.fail = et("2026-12-04", 9), True, True
    ref = data.history("US", "AAA", "1d", "1996-12-01", "2026-12-02")
    check("확인하지 못한 채 저장분을 쓰면 알림", [n for n in ref.notes if old in n] and set(ref.bars().c) == {50.0}, str(ref.notes))
    toss.fail = yahoo.fail = False
    clock.ts, yahoo.calls[:] = et("2026-12-03", 12), yahoo.calls[:2]
    clock.ts, yahoo.daily_scale = et("2026-12-04", 12), 0.5
    ref = data.history("US", "AAA", "1d", "1996-12-01", "2026-12-04")
    check("수정주가가 바뀌면 전부 다시", len(yahoo.calls) == 4 and set(ref.bars().c) == {25.0},
          f"{len(yahoo.calls)} {set(ref.bars().c)}")

    data, toss, yahoo, _c = make(et("2026-12-01", 12))
    seen = []
    ref = data.history("US", "AAA", "5m", "2026-11-02", "2026-11-30", seen.append)
    check("최근 분봉은 Yahoo 1번", len(yahoo.calls) == 1 and toss.count(interval="1m") == 0 and seen[-1] == 1.0)
    check("휴장은 빠진 날로 알리지 않거나 사유를 적음", ref.source == "yahoo" and ref.count > 1000
          and all("2026-11-27" not in n for n in ref.notes), str(ref.notes))
    yahoo.fail = True
    ref = data.history("US", "BBB", "5m", "2026-11-30", "2026-11-30")
    check("Yahoo 실패면 토스", ref.source == "toss" and ref.count == 78, f"{ref.source} {ref.count}")
    toss.fail = True
    check("둘 다 실패면 HistoryError", raises(md.HistoryError, lambda: data.history("US", "CCC", "1d", "2020-01-01", "2026-11-30")))
    check("환율 실패면 HistoryError", raises(md.HistoryError, lambda: data.fx_daily("2026-11-01", "2026-11-05")))
    yahoo.fail = False
    fx = data.fx_daily("2026-11-06", "2026-11-09")
    check("환율: 주말은 직전 값", list(fx) == ["2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09"]
          and set(fx.values()) == {1300.0}, str(fx))
    check("배당 없음은 빈 목록", data.dividends("US", "AAA", "2026-01-01", "2026-11-30") == [])
    data, toss, yahoo, _c = make(et("2026-12-01", 12))
    check("짧은 기간의 일봉도 배당이 섞이지 않은 Yahoo 먼저", data.history("US", "AAA", "1d", "2026-11-02", "2026-11-30").source == "yahoo")
    yahoo.fail = True
    check("Yahoo 가 안 되면 일봉도 토스", data.history("US", "BBB", "1d", "2026-11-02", "2026-11-30").source == "toss")
    yahoo.fail = False

    toss.fail = False
    closes = [(d, 70.0) for d in weekdays("2026-08-01", "2026-11-30")]
    toss.daily[("DDD", "true")] = closes
    calls = toss.count(interval="1d")
    bars = data.daily_bars("US", "DDD", 40)
    data.daily_bars("US", "DDD", 40)
    check("일봉은 전 거래일까지, 하루 한 번", len(bars.t) == 40 and bars.source == "toss"
          and toss.count(interval="1d") == calls + 1, f"{len(bars.t)} {bars.source}")


def test_cache():
    """캐시 손상·상한, 저장 모양, 백업 제외"""
    folder = tempfile.mkdtemp(dir=TEMP)
    data, toss, _y, _c = make(et("2026-12-01", 8), folder=folder)
    data.decision_bars("US", "AAA", "5m", 70)
    minute_dir = os.path.join(folder, "minute")
    names = sorted(os.listdir(minute_dir))
    check("하루 파일, 임시 파일 없음", len(names) == 1 and names[0].startswith("US_AAA_toss_2026-11-30"), str(names))
    with open(os.path.join(minute_dir, names[0]), "wb") as f:
        f.write(b"broken")
    data, toss, _y, _c = make(et("2026-12-01", 8), folder=folder)
    check("깨진 캐시는 다시 받음", len(data.decision_bars("US", "AAA", "5m", 70).t) == 70 and toss.count() == 2)

    folder = tempfile.mkdtemp(dir=TEMP)
    data, _t, _y, _c = make(et("2026-12-01", 8), folder=folder, max_cache_bytes=60_000)
    data.decision_bars("US", "AAA", "15m", 400)
    total = sum(os.path.getsize(os.path.join(r, n)) for r, _d, files in os.walk(folder) for n in files)
    check("상한을 넘지 않음", total <= 60_000, str(total))

    from core import backup_service
    check("백업에서 제외", "trade_cache" in backup_service.EXCLUDED_DIRS)
    check("프로세스에 하나", md.get_market_data() is md.get_market_data())


def test_basis():
    """저장분의 가격 기준: 분할 뒤의 옛 저장분을 버림, 일봉 받는 횟수"""
    folder = tempfile.mkdtemp(dir=TEMP)
    data, toss, _y, clock = make(et("2026-11-30", 15), folder=folder)
    for symbol in ("AAA", "BBB"):
        data.decision_bars("US", symbol, "5m", 100)
    data.history("US", "AAA", "5m", "2026-11-23", "2026-11-25")
    minute_dir = os.path.join(folder, "minute")
    others = sorted(n for n in os.listdir(minute_dir) if n.startswith("US_BBB"))
    clock.ts, toss.scale = et("2026-12-01", 11), 0.1
    bars = data.decision_bars("US", "AAA", "5m", 100)
    check("옛 가격과 새 가격이 섞이지 않음", len(bars.t) == 100 and bars.c.max() < 20, str(bars.c.max()))
    check("백테스트 저장분도 버림", not [n for n in os.listdir(minute_dir) if n.startswith("hist_US_AAA")])
    check("다른 종목 저장분은 그대로", others and set(others) <= set(os.listdir(minute_dir)))

    data, toss, _y, clock = make(et("2026-12-01", 8))
    data.daily_bars("US", "AAA", 100)
    first = toss.count(interval="1d")
    data.daily_bars("US", "AAA", 100)
    clock.ts = et("2026-12-01", 9, 31)
    for _ in range(3):
        data.daily_bars("US", "AAA", 100)
    clock.ts = et("2026-12-01", 14)
    data.daily_bars("US", "AAA", 100)
    check("장 전에 받았으면 열린 뒤 한 번만 더", toss.count(interval="1d") == first + 1, f"{first} {toss.count(interval='1d')}")

    data, toss, _y, _c = make(et("2026-12-01", 8), folder=folder)
    toss.daily[("BBB", "true")] = [("2025-01-02", 50.0)]          # 저장분과 겹치는 날이 하나도 없음
    clock_later = et("2026-12-02", 11)
    data._now.ts = clock_later
    data.daily_bars("US", "BBB", 100)
    check("겹치는 날이 없으면 버림", not set(others) & set(os.listdir(minute_dir)))

    folder = tempfile.mkdtemp(dir=TEMP)
    os.makedirs(os.path.join(folder, "minute"))
    data, _t, _y, _c = make(et("2026-12-01", 8), folder=folder)
    stale = data._day_path("US", "AAA", "toss", "2026-11-30")
    data._save(stale, np.array([minute_row(et("2026-11-30", 10))]), "US", "toss")
    os.utime(stale)
    data.daily_bars("US", "AAA", 100)
    check("견줄 일봉이 없는 분봉 저장분은 버림", not os.path.exists(stale))

    data, toss, yahoo, clock = make(et("2026-12-01", 11))
    toss.fail, yahoo.fail = True, True
    for _ in range(6):
        data.daily_bars("US", "AAA", 100)
    check("실패하면 60초 동안 다시 부르지 않음", toss.count() == 1 and len(yahoo.calls) == 1, f"{toss.count()} {len(yahoo.calls)}")
    toss.fail = False
    check("가상 쪽 실패가 실거래를 막지 않음", len(data.daily_bars("US", "AAA", 100, priority=LIVE).t) == 100)

    data, toss, yahoo, clock = make(et("2026-11-30", 15))
    data.decision_bars("US", "AAA", "5m", 100)
    clock.ts, toss.scale, toss.fail_daily, yahoo.fail = et("2026-12-01", 11, 0) + 3, 0.1, True, True
    bars = data.decision_bars("US", "AAA", "5m", 100)
    check("가격 기준을 확인하지 못하면 오늘 봉만", len(bars.t) == 18 and bars.c.max() < 20, f"{len(bars.t)} {bars.c.max()}")
    toss.fail_daily = False
    clock.ts += 61
    bars = data.decision_bars("US", "AAA", "5m", 100)
    check("확인되면 지난 날까지", len(bars.t) == 100 and bars.c.max() < 20, f"{len(bars.t)} {bars.c.max()}")


def test_adjust_memory():
    """분할 비율 기억: 1.0 은 5분, 분할은 계속, Yahoo 는 그날 일봉이 있어야 1.0"""
    day, prev = "2026-12-01", "2026-11-30"
    data, toss, yahoo, clock = make(et(day, 0, 5))
    toss.daily[("AAA", "true")] = toss.daily[("AAA", "false")] = [(prev, 100.0)]
    check("처음은 1.0", data.price_adjustment("US", "AAA", day) == 1.0)
    toss.daily[("AAA", "true")] = [(prev, 10.0)]
    clock.ts += 301
    check("5분 뒤 다시 물어 0.1", abs(data.price_adjustment("US", "AAA", day) - 0.1) < 1e-9)
    calls = toss.count()
    clock.ts += 3600
    data.price_adjustment("US", "AAA", day)
    check("분할 비율은 계속 기억", toss.count() == calls)
    yahoo.clock = Clock(et("2026-11-30", 20))
    data, _t, _y, _c = make(et(day, 9, 20), configured=False)
    data._yahoo_get = lambda url, params: (200, json.dumps({"chart": {"result": [{"timestamp": []}]}}).encode())
    check("그날 일봉이 없으면 None", data.price_adjustment("US", "AAA", day) is None)


def test_outage_and_live():
    """잠깐 끊김, 실거래 우선, 오늘 토스 봉이 없으면 바로 Yahoo, 지난 날 실패도 셈"""
    day = "2026-12-01"
    for minutes_down, want in ((2, "toss"), (3, "yahoo")):
        data, toss, _y, clock = make(et(day, 10, 0, 3))
        data.decision_bars("US", "AAA", "5m", 50)
        toss.fail = True
        for _ in range(minutes_down):
            clock.ts += 60
            data.decision_bars("US", "AAA", "5m", 50)
        check(f"{minutes_down}분 끊김 → {want}", data.decision_bars("US", "AAA", "5m", 50).source == want)

    data, toss, yahoo, _c = make(et(day, 10))
    toss.fail, yahoo.fail = True, True
    data.minute_bars("US", ["AAA"], 0, NORMAL)
    toss.fail = False
    live = data.minute_bars("US", ["AAA"], 0, LIVE)
    check("같은 분의 가상 실패 뒤에도 실거래는 직접 해 봄", "AAA" in live and live["AAA"].source == "toss")

    data, toss, _y, _c = make(et(day, 8))
    toss.fail = True
    check("오늘 토스 봉이 없으면 바로 Yahoo", data.decision_bars("US", "AAA", "5m", 30).source == "yahoo")

    data, toss, yahoo, clock = make(et(day, 10, 0, 3))
    data.decision_bars("US", "AAA", "5m", 50, max_fetch=1)
    route = toss.route

    def past_down(path, p):
        if p.get("interval") == "1m" and p.get("before"):
            raise RuntimeError("지난 날만 실패")
        return route(path, p)

    toss.route = past_down
    sources = []
    for _ in range(3):
        clock.ts += 60
        sources.append(data.decision_bars("US", "AAA", "15m", 400).source)
        data.decision_bars("US", "AAA", "15m", 400)               # 같은 분은 한 번만 셈
    check("지난 날 실패도 3분 연속이면 Yahoo", sources == ["toss", "toss", "yahoo"], str(sources))


def test_calendar_and_history():
    """장 운영 잠금·사이에 낀 휴장, 특별한 날 백테스트, 짧게 받은 자료"""
    data, toss, _y, _c = make(et("2026-12-01", 11))
    data.market_day("US", "2026-11-27")
    calls = toss.count("calendar")
    check("영업일 사이에 낀 평일은 휴장", data.market_day("US", "2026-11-26") is None and toss.count("calendar") == calls)
    toss.delay = 0.8
    slow = threading.Thread(target=lambda: data.market_day("US", "2026-10-07"))
    slow.start()
    time.sleep(0.1)
    begin = time.perf_counter()
    data.market_day("US", "2026-11-27")
    check("이미 아는 날은 잠금 없이", time.perf_counter() - begin < 0.2)
    slow.join()

    data, toss, _y, _c = make(mt.at("KR", "2026-11-23", 18), market="KR")
    ref = data.history("KR", "000001", "5m", "2026-11-19", "2026-11-19")
    check("늦게 여는 날의 마지막 시간까지", ref.source == "yahoo" and ref.first_ts == mt.at("KR", "2026-11-19", 10)
          and ref.last_ts == mt.at("KR", "2026-11-19", 16, 25), f"{ref.first_ts} {ref.last_ts}")

    data, toss, yahoo, clock = make(et("2026-12-22", 18))
    toss.fail = True
    short = data.history("US", "AAA", "5m", "2026-10-05", "2026-12-18")
    toss.fail, clock.ts = False, clock.ts + 3600
    full = data.history("US", "AAA", "5m", "2026-10-05", "2026-12-18")
    check("짧게 받은 자료가 남지 않음", short.source == "yahoo" and full.source == "toss"
          and mt.local_date("US", full.first_ts) == "2026-10-05", f"{short.source} {full.source}")


def test_search_and_input():
    """종목 검색의 실패·뒤에서 새로 받기, 입력 검사, 날짜 바뀜의 잠금, 저장 때 폴더를 훑지 않음"""
    data, toss, _y, clock = make(et("2026-12-01", 11))
    toss.fail = True
    for q in ("예", "예시", "예시전"):
        data.search_symbols("US", q)
    check("실패하면 1분 동안 다시 부르지 않음", toss.count("stocks") == 1, str(toss.count("stocks")))
    toss.fail, clock.ts = False, clock.ts + 61
    check("돌아오면 찾아짐", bool(data.search_symbols("US", "예시")))
    clock.ts, toss.delay = clock.ts + 86400, 0.2
    before = toss.count("stocks")
    begin = time.perf_counter()
    found = [data.search_symbols("US", "예시") for _ in range(3)]
    check("다음 날은 어제 목록으로 바로", all(found) and time.perf_counter() - begin < 0.15)
    time.sleep(1.5)
    check("뒤에서 한 번만 새로 받음", toss.count("stocks") == before + 4 and not data._symbols_busy,
          f'{toss.count("stocks") - before}')
    toss.delay = 0.0

    check("글자가 아닌 종목 거부", all(raises(ValueError, lambda s=s: data.decision_bars("US", s, "5m", 10))
                               for s in (None, 5, b"AAA")))
    bad = ["20261201", "2026-W49-1", "../../x", "2026-12-1"]
    check("날짜는 YYYY-MM-DD 만", all(raises(ValueError, lambda d=d: data.history("US", "AAA", "1d", d, "2026-11-30"))
                                  for d in bad))

    series = data._get_series("US", "AAA", NORMAL)
    clock.ts += 86400
    held, release = threading.Event(), threading.Event()

    def hold():
        with series.lock:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    roller = threading.Thread(target=lambda: data._get_series("US", "AAA", NORMAL))
    roller.start()
    time.sleep(0.1)
    free = data._lock.acquire(timeout=0.5)
    if free:
        data._lock.release()
    check("날짜 바꾸기는 series.lock 을 기다리고 self._lock 은 비어 있음", roller.is_alive() and free)
    release.set()
    holder.join()
    roller.join()

    rows = np.array([minute_row(et("2026-12-01", 10))])
    data._save(os.path.join(data._dir, "minute", "US_AAA_toss_x0.npz"), rows, "US", "toss")
    scans, real = [], os.scandir
    os.scandir = lambda path: scans.append(path) or real(path)
    try:
        for i in range(5):
            data._save(os.path.join(data._dir, "minute", f"US_AAA_toss_x{i}.npz"), rows, "US", "toss")
    finally:
        os.scandir = real
    total = sum(os.path.getsize(os.path.join(r, n)) for r, _d, files in os.walk(data._dir) for n in files)
    check("상한 아래면 훑지 않고 합을 맞게 셈", not scans and data._size == total, f"{len(scans)} {data._size} {total}")


if __name__ == "__main__":
    code = h.finish([test_time, test_minutes, test_aggregate, test_no_trade, test_source, test_past_days, test_coalesce,
                     test_values, test_adjustment, test_daily_and_history, test_cache, test_basis, test_adjust_memory,
                     test_outage_and_live, test_calendar_and_history, test_search_and_input])
    shutil.rmtree(TEMP, ignore_errors=True)
    sys.exit(code)
