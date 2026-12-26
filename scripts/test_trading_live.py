"""
실거래(live_orders, live_runner, live_preflight, live_lease, legacy_import) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다. 설계 13장.

주문과 보유를 실제로 들고 있는 가짜 토스 서버를 두고, 봇이 어긴 것이 없는지 서버 쪽에서 셉니다. 시계는 가짜입니다.
  주문    한 번만 내기, 부분 체결, 답이 안 옴(처리됨/안 됨), 9분, 찾기와 묻기, 취소 중 체결, 반대 주문, 가격 단위
  지키기  현재가 두 번으로 손절, 손절은 상한·멈춤에 막히지 않음, 하루 손실, 시세 모름
  사용자  직접 가진 종목, 직접 낸 주문, 직접 판 것
  멈춤    재시작, 저장 실패, 깨진 기록, 끄기, 모두 팔고 끄기, 옛 봇과 함께 켜지지 않음
  무작위  고장·재시작·사용자 행동을 섞어 수천 바퀴. 바퀴마다 규칙을 확인

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_live.py [시험 이름 …] [--rounds 판수] [--cycles 바퀴수] [--seed 씨앗]
"""
import argparse
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import threading
from collections import Counter
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 이 import 들이 네트워크 차단과 운영 data/ 해시 확인을 함께 켭니다
from test_trading_engine import NO_FILTERS, bars_of, check, daily_bars, finish, make_raw, market_day, trading_dates  # noqa: E402
from test_trading_paper import Clock, FakeData, Notes, flat_minutes  # noqa: E402
import test_trading_paper as paper  # noqa: E402

import requests  # noqa: E402

from core.trading import legacy_import, live_lease, live_orders, market_time as mt, paper_runner, storage  # noqa: E402
from core.trading.accounts import AccountError  # noqa: E402
from core.trading.config_schema import validate_config  # noqa: E402
from core.trading.live_orders import AID, RealStore  # noqa: E402
from core.trading.live_runner import LiveHub  # noqa: E402
from core.trading.market_data import Quote  # noqa: E402
from core.trading.models import Bars, LastExit, day_number  # noqa: E402
from core.trading.toss_client import GROUP_RATES, TossClient  # noqa: E402

TEMP = tempfile.mkdtemp(prefix="trading_live_test_")
live_lease.FOLDER = os.path.join(TEMP, "lease", "real")         # 자리표가 운영 폴더를 보지 않게
SECRETS = ("tk-secret", "client-secret-value", "987654321", "55566677788")       # 토큰, 비밀 키, 계좌 순번, 계좌 번호
LOGS = []


class _Keep(logging.Handler):
    def emit(self, record):
        LOGS.append(record.getMessage())


logging.getLogger("vwap_bot").addHandler(_Keep())
logging.getLogger("vwap_bot").setLevel(logging.INFO)
logging.getLogger("vwap_bot").propagate = False
paper_runner._Feed._each = lambda self, work, items: [work(i) for i in items]       # 시험에서는 차례로(수천 번 스레드를 만들지 않게)

DATES = trading_dates(4)
DAYS = [market_day(d) for d in DATES]
ARGS = argparse.Namespace(rounds=8, cycles=500, seed=20261225)


class Killed(BaseException):
    """프로세스가 아무 때나 꺼짐."""


# ---------------------------------------------------------------------------
# 가짜 토스
# ---------------------------------------------------------------------------
class Reply:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        return self._body


def fail(status, code, data=None):
    return Reply(status, {"error": {"code": code, "message": "본문은 로그에 남으면 안 됨 " + SECRETS[2], "data": data}})


class Toss:
    """주문·보유·돈을 가진 서버. 봇이 해서는 안 되는 일을 하면 bad 에 적습니다."""

    def __init__(self, clock, price, day_of, market="US"):
        self.clock, self.price, self.day_of, self.market = clock, price, day_of, market
        self.orders, self.keys, self.accepted = {}, {}, Counter()
        self.stock = {"user": Counter(), "bot": Counter()}
        self.bought, self.sold = Counter(), Counter()       # 봇 주문으로 체결된 양
        self.cash, self.count = 1_000_000.0, 0
        self.fee_pct, self.fee_later = 0.1, False
        self.faults = []                                    # [(방법, 경로 일부, 종류, 남은 횟수)]
        self.chaos = None                                   # (방법, 경로) → 종류 | None
        self.portion = None                                 # (주문, 남은 양) → 이번에 체결할 양
        self.lag, self.history = 0, []                      # 보유 조회가 늦는 초
        self.cancel_delay, self.fill_on_cancel = 0, False
        self.tick, self.halted = 0.01, set()
        self.warnings, self.stocks = {}, {}
        self.refuse, self.late_reject = {}, set()           # 종목 → 접수 전에 거절할 코드, 매도를 접수한 뒤에 거부하는 종목
        self.after = 4 * 3600 if market == "US" else 0      # 미국의 당일 주문은 애프터마켓이 끝날 때까지 살아 있음
        self.close_partial = False                          # 일부만 체결된 채 장이 끝난 주문을 PARTIAL_FILLED 로 끝냄
        self.limits = None                                  # {"order", "budget", "slots"} 를 주면 접수할 때마다 셈
        self.bad, self.calls, self.posts = [], Counter(), []
        self.account_no = SECRETS[3]

    # ---- 체결
    def step(self):
        now, day = self.clock.now, self.day_of(self.clock.now)
        for o in list(self.orders.values()):
            if o["status"] == "PENDING_CANCEL" and now >= o["cancel_ts"]:
                self._end(o, "CANCELED")
            if o["closed"]:
                continue
            if day is None or now >= day.close_ts + self.after:
                self._end(o, "PARTIAL_FILLED" if self.close_partial and o["filled"] else "CANCELED")
                continue
            if o["symbol"] in self.late_reject and o["side"] == "SELL":
                self._end(o, "REJECTED")
                continue
            price = self.price(o["symbol"])
            hit = o["orderType"] == "MARKET" or (price <= o["price"] if o["side"] == "BUY" else price >= o["price"])
            if o["symbol"] not in self.halted and hit and (now > o["ts"] or o["orderType"] == "MARKET"):
                left = o["quantity"] - o["filled"]
                self.fill(o, left if self.portion is None else min(left, self.portion(o, left)), price)
        if not self.history or self.history[-1][0] != now:
            self.history.append((now, self.total()))
            del self.history[:-200]

    def fill(self, o, qty, price=None):
        if qty <= 0:
            return
        price = self.price(o["symbol"]) if price is None else price
        sign = 1 if o["side"] == "BUY" else -1
        o["filled"] += qty
        o["amount"] += qty * price
        o["filled_ts"] = self.clock.now
        self.cash -= sign * qty * price + qty * price * self.fee_pct / 100
        self.stock[o["owner"]][o["symbol"]] += sign * qty
        if o["owner"] == "bot":
            (self.bought if sign > 0 else self.sold)[o["symbol"]] += qty
            if self.sold[o["symbol"]] > self.bought[o["symbol"]]:
                self.bad.append("봇이 산 것보다 많이 팖")
        if o["filled"] >= o["quantity"]:
            self._end(o, "FILLED")
        elif o["status"] != "PENDING_CANCEL":
            o["status"] = "PARTIAL_FILLED"

    def _end(self, o, status):
        o["status"], o["closed"] = status, True

    def total(self):
        out = Counter()
        for part in self.stock.values():
            out.update(part)
        return {s: q for s, q in out.items() if q > 0}

    def open(self, owner=None, symbol=None, side=None):
        return [o for o in self.orders.values() if not o["closed"]
                and owner in (None, o["owner"]) and symbol in (None, o["symbol"]) and side in (None, o["side"])]

    # ---- 사용자의 행동
    def user_order(self, symbol, side, qty, price):
        o = self._new("user", {"symbol": symbol, "side": side, "orderType": "LIMIT", "quantity": str(qty), "price": str(price)})
        return o

    def user_cancel(self, o):
        if not o["closed"]:
            self._end(o, "CANCELED")

    def _new(self, owner, body):
        self.count += 1
        o = {"id": f"T{self.count:06d}", "owner": owner, "symbol": body["symbol"], "side": body["side"], "orderType": body["orderType"],
             "quantity": int(body["quantity"]), "price": float(body["price"]) if "price" in body else None, "ts": self.clock.now,
             "filled": 0, "amount": 0.0, "filled_ts": None, "status": "PENDING", "key": body.get("clientOrderId"), "cancel_ts": None,
             "closed": False}
        self.orders[o["id"]] = o
        return o

    def row(self, o):
        fee = o["amount"] * self.fee_pct / 100
        ready = o["filled"] > 0 and not self.fee_later
        return {"orderId": o["id"], "symbol": o["symbol"], "side": o["side"], "orderType": o["orderType"], "timeInForce": "DAY",
                "status": o["status"], "price": None if o["price"] is None else str(o["price"]), "quantity": str(o["quantity"]),
                "orderedAt": mt.to_iso(o["ts"]), "currency": "USD",
                "execution": {"filledQuantity": str(o["filled"]), "averageFilledPrice": str(o["amount"] / o["filled"]) if o["filled"] else None,
                              "filledAmount": str(o["amount"]) if o["filled"] else None, "commission": str(fee) if ready else None,
                              "tax": "0" if ready else None, "filledAt": mt.to_iso(o["filled_ts"]) if o["filled_ts"] else None}}

    # ---- 요청
    def __call__(self, method, url, headers=None, params=None, json=None, data=None, timeout=None, **_):
        path = url.split("tossinvest.com")[1]
        if path == "/oauth2/token":
            return Reply(200, {"access_token": SECRETS[0], "expires_in": 86400})
        self.step()
        self.calls[(method, re.sub(r"T\d+", "*", path))] += 1
        kind = self._fault(method, path)
        if kind == "kill_before":
            raise Killed
        if kind == "drop":
            raise requests.exceptions.ReadTimeout(SECRETS[2])
        if kind == "500":
            return fail(500, "internal-error")
        if kind == "429":
            return Reply(429, {"error": {"code": "rate-limited"}}, {"Retry-After": "0.001"})
        if kind == "401":                                   # 밀려난 토큰(token-revoked)은 test_trading_toss_client 에서. 그 횟수는 실제 시계로 셈
            return fail(401, "expired-token")
        reply = self.answer(method, path, params or {}, json)
        if kind == "409":
            return fail(409, "request-in-progress")
        if kind == "kill_after":
            raise Killed
        if kind == "lost":
            raise requests.exceptions.ReadTimeout(SECRETS[2])
        if kind == "lost500":
            return fail(500, "internal-error")
        return reply

    def _fault(self, method, path):
        for i, (m, part, kind, left) in enumerate(self.faults):
            if m == method and part in path:
                if left > 1:
                    self.faults[i] = (m, part, kind, left - 1)
                else:
                    del self.faults[i]
                return kind
        return self.chaos(method, path) if self.chaos else None

    def answer(self, method, path, params, body):
        ok = lambda result: Reply(200, {"result": result})  # noqa: E731
        if path == "/api/v1/orders" and method == "POST":
            return self.place(body)
        if path == "/api/v1/orders":
            live = params["status"] == "OPEN"
            rows = [o for o in self.orders.values() if o["closed"] != live and params.get("symbol") in (None, o["symbol"])
                    and params.get("from", "") <= mt.to_iso(o["ts"])[:10] <= params.get("to", "9")]
            if live:
                return ok({"orders": [self.row(o) for o in rows], "nextCursor": None, "hasNext": False})
            start = int(params.get("cursor") or 0)
            page = rows[start:start + 3]                    # 여러 쪽을 끝까지 읽는지 보려고 작게 나눔
            more = start + 3 < len(rows)
            return ok({"orders": [self.row(o) for o in page], "nextCursor": str(start + 3) if more else None, "hasNext": more})
        found = re.fullmatch(r"/api/v1/orders/(\w+)(/cancel)?", path)
        if found:
            o = self.orders.get(found.group(1))
            if o is None:
                return fail(404, "order-not-found")
            return self.cancel(o) if found.group(2) else ok(self.row(o))
        if path == "/api/v1/holdings":
            seen = next((t for at, t in reversed(self.history) if at <= self.clock.now - self.lag), {}) if self.lag else self.total()
            return ok({"items": [{"symbol": s, "quantity": str(q)} for s, q in seen.items()]})
        if path == "/api/v1/buying-power":
            return ok({"cashBuyingPower": str(self.free())})
        if path == "/api/v1/sellable-quantity":
            return ok({"sellableQuantity": str(self.sellable(params["symbol"]))})
        if path == "/api/v1/commissions":
            return ok([{"marketCountry": self.market, "commissionRate": str(self.fee_pct / 100)}])
        if path == "/api/v1/accounts":
            return ok([{"accountNo": "10020030040", "accountSeq": 1, "accountType": "BROKERAGE"},
                       {"accountNo": self.account_no, "accountSeq": int(SECRETS[2]), "accountType": "BROKERAGE"}])
        if path == "/api/v1/stocks":
            return ok([{"symbol": params["symbols"], "status": "ACTIVE", "leverageFactor": None, **self.stocks.get(params["symbols"], {})}])
        if path.endswith("/warnings"):
            return ok([{"warningType": w} for w in self.warnings.get(path.split("/")[-2], ())])
        self.bad.append(f"모르는 주소 {method} {path}")
        return fail(404, "not-found")

    def free(self):
        return self.cash - sum((o["quantity"] - o["filled"]) * o["price"] for o in self.open(side="BUY"))

    def sellable(self, symbol):
        return self.total().get(symbol, 0) - sum(o["quantity"] - o["filled"] for o in self.open(symbol=symbol, side="SELL"))

    def place(self, body):
        key = body["clientOrderId"]
        self.posts.append((self.clock.now, dict(body)))
        if "confirmHighValueOrder" in body:
            self.bad.append("1억 원 이상 확인 값을 보냄")
        if not re.fullmatch(r"[a-zA-Z0-9\-_]{1,36}", key):
            return fail(400, "invalid-request")
        known = self.keys.get(key)
        if known and self.clock.now - known[1] < 600:
            if known[2] != body:
                self.bad.append("같은 번호로 다른 본문")
                return fail(422, "idempotency-key-conflict")
            return Reply(200, {"result": {"orderId": known[0], "clientOrderId": key}})
        day = self.day_of(self.clock.now)
        if day is None or not day.open_ts <= self.clock.now < day.close_ts:
            return fail(422, "order-hours-closed")
        if body["orderType"] == "LIMIT":
            steps = float(body["price"]) / self.tick
            if abs(steps - round(steps)) > 1e-6:
                return fail(400, "invalid-request", {"field": "price", "tickSize": str(self.tick), "nearestPrices": []})
        other = "SELL" if body["side"] == "BUY" else "BUY"
        if self.open(symbol=body["symbol"], side=other):
            return fail(409, "opposite-pending-order-exists")
        qty = int(body["quantity"])
        if body["symbol"] in self.refuse:
            return fail(422, self.refuse[body["symbol"]])
        if qty * float(body.get("price") or self.price(body["symbol"])) >= (100_000_000 if self.market == "KR" else 65_000):
            return fail(400, "confirm-high-value-required", {"field": "confirmHighValueOrder"})
        if body["side"] == "SELL" and qty > self.sellable(body["symbol"]):
            return fail(422, "insufficient-sellable-quantity")
        if body["side"] == "BUY" and qty * float(body["price"]) > self.free():
            return fail(422, "insufficient-buying-power")
        o = self._new("bot", body)
        self.keys[key] = (o["id"], self.clock.now, dict(body))
        self.accepted[key] += 1
        self._watch(o)
        self.step()
        return Reply(200, {"result": {"orderId": o["id"], "clientOrderId": key}})

    def _watch(self, o):
        """접수되는 순간에 한도를 셉니다."""
        if self.accepted[o["key"]] > 1:
            self.bad.append("같은 의도로 주문이 두 번 접수됨")
        if o["side"] == "SELL":
            out = sum(x["quantity"] - x["filled"] for x in self.open("bot", o["symbol"], "SELL"))
            if out > self.stock["bot"][o["symbol"]]:
                self.bad.append("봇이 산 것보다 많은 매도 주문")
        elif self.limits:
            if o["quantity"] * o["price"] > self.limits["order"] + 0.01:
                self.bad.append("1회 최대 금액을 넘음")
            symbols = {s for s, q in self.stock["bot"].items() if q > 0} | {x["symbol"] for x in self.open("bot", side="BUY")}
            if len(symbols) > self.limits["slots"]:
                self.bad.append(f"종목 수를 넘음 {sorted(symbols)}")
            waiting = sum((x["quantity"] - x["filled"]) * x["price"] for x in self.open("bot", side="BUY"))
            spent = sum(self.stock["bot"][s] * self.limits["cost"](s) for s in symbols)
            if waiting + spent > self.limits["budget"] + 0.01:
                self.bad.append(f"총액을 넘음 {waiting + spent:.2f}")

    def cancel(self, o):
        if o["owner"] == "user":
            self.bad.append("사용자의 주문을 취소함")
        if self.fill_on_cancel and not o["closed"]:
            self.fill(o, o["quantity"] - o["filled"], o["price"] or self.price(o["symbol"]))
        if o["closed"] or o["status"] == "PENDING_CANCEL":
            return fail(409, "already-" + ({"FILLED": "filled", "REJECTED": "rejected"}.get(o["status"], "canceled") if o["closed"] else "processing"))
        self.count += 1
        o["status"], o["cancel_ts"] = "PENDING_CANCEL", self.clock.now + self.cancel_delay
        if not self.cancel_delay:
            self._end(o, "CANCELED")
        return Reply(200, {"result": {"orderId": f"T{self.count:06d}"}})


class Market(FakeData):
    """토스에서 온 것처럼 내주는 시세. 1분 안에서는 앞의 30초는 시가, 뒤의 30초는 종가입니다."""

    def __init__(self, *args):
        super().__init__(*args)
        self.force, self.quiet, self.sources = {}, set(), "toss"
        self.day_source = "toss"

    def now_price(self, symbol):
        if symbol in self.force:
            return self.force[symbol]
        rows, now = self.rows[symbol], self.clock.now
        i = max(0, paper.bisect_right(self.starts[symbol], now) - 1)
        return rows[i][1] if now - rows[i][0] < 30 else rows[i][4]

    def _mark(self, bars):
        return Bars(bars.t, bars.o, bars.h, bars.l, bars.c, bars.v, bars.day, self.sources)

    def market_day(self, market, date, priority=1):
        found = super().market_day(market, date)
        return found and replace(found, source=self.day_source)

    def minute_bars(self, market, symbols, since, priority):
        return {s: self._mark(b) for s, b in super().minute_bars(market, symbols, since, priority).items()}

    def decision_bars(self, *args, **kwargs):
        return self._mark(super().decision_bars(*args, **kwargs))

    def daily_bars(self, market, symbol, days, priority=1):
        return self._mark(super().daily_bars(market, symbol, days))

    def price_adjustment(self, market, symbol, day, priority=1):
        return super().price_adjustment(market, symbol, day)

    def last_prices(self, symbols, priority):
        self._count("last_prices")
        assert priority == 1
        return {s: Quote(self.now_price(s), int(self.clock.now)) for s in symbols if s not in self.quiet}


# ---------------------------------------------------------------------------
# 한 벌
# ---------------------------------------------------------------------------
RAW = {**NO_FILTERS, "bar": "1m", "methods__vwap_reversion__params__n_pct": 0.3, "methods__vwap_reversion__params__m_pct": 0.5,
       "limits__position_pct": 20, "limits__reprice_min_sec": 60, "limits__max_positions": 3, "limits__orders_per_hour": 60,
       "limits__orders_per_day": 200, "cost__fee_buy_pct": 0.1, "cost__fee_sell_pct": 0.1}


class Live:
    client_id = "client-id"

    def __init__(self, prices, start=True, days=None, market="US", **raw):
        """prices: {종목: [(거래일, 가격 목록)]} 또는 {종목: 가격 목록}(첫날)."""
        self.days = days or DAYS
        minutes = {s: b if isinstance(b, Bars) else flat_minutes(p if isinstance(p[0], tuple) else [(self.days[0], p)])
                   for s, p in prices.items() for b in [p]}
        self.clock = Clock(self.days[0].open_ts - 600)
        past = {s: daily_bars(self.days[0].date, count=80, price=float(b.o[0]), volume=5e6) for s, b in minutes.items()}
        self.data = Market(self.clock, self.days, minutes, past)
        self.server = Toss(self.clock, self.data.now_price, self.day_of, market)
        self.root, self.notes = tempfile.mkdtemp(dir=TEMP), Notes()
        self.open_up()
        self.store.create(market)
        self.raw = make_raw(kind="real", market=market, symbols=tuple(prices), **{**RAW, **raw})
        self.save(self.raw)
        if start:
            self.hub.start_account()

    def day_of(self, now):
        return next((d for d in self.days if d.open_ts - 3600 <= now < d.close_ts + 5 * 3600), None)

    def sleep(self, sec):
        self.clock.now += sec
        self.server.step()

    def open_up(self):
        """서버 프로세스가 새로 뜬 것처럼 저장소와 실행기를 다시 만듭니다."""
        live_lease._starting.clear()
        live_lease._conflict = False
        self.client = TossClient(self.server, {name: 1e9 for name in GROUP_RATES})
        self.client.configure(self.client_id, SECRETS[1], SECRETS[2])
        self.store = RealStore(self.root, now=self.clock)
        self.hub = LiveHub(self.store, self.client, self.data, self.notes, now=self.clock, sleep=self.sleep)
        self.desk = self.hub.desk

    def reopen(self):
        self.open_up()
        self.hub.start_thread = lambda: None                # 시험은 바퀴를 직접 돌립니다
        self.hub.restore()
        self.hub._auto_thread = False

    def save(self, raw):
        self.raw = raw
        return self.store.save_config(AID, raw, self.store.raw_config(AID)["rev"], "시험")

    def change(self, **changes):
        self.save(make_raw(kind="real", symbols=[i["symbol"] for i in self.raw["symbols"]], **{**RAW, **changes}))

    def once(self, step=5):
        self.server.step()
        self.hub.run_once()
        self.clock.now += step

    def at(self, minute, sec=0):
        """첫날 장 시작 뒤 minute 분까지 돌립니다."""
        self.until(self.days[0].open_ts + minute * 60 + sec)

    def until(self, end):
        while self.clock.now < end:
            self.once()

    @property
    def book(self):
        return self.store.book(AID)

    @property
    def held(self):
        return {s: p.qty for s, p in self.book.state.positions.items()}

    def true(self):
        return {s: q for s, q in self.server.stock["bot"].items() if q > 0}

    def bot_orders(self, side=None):
        return [o for o in self.server.orders.values() if o["owner"] == "bot" and side in (None, o["side"])]

    def said(self, part):
        return [m for _k, m in self.notes.sent if part in m]


def dip(minute=5, low=99.5, count=390, base=100.0, then=None):
    """minute 분까지 base, 그 뒤 low. then: {분: 가격}."""
    out, price = [], base
    for m in range(count):
        price = low if m == minute else (then or {}).get(m, price)
        out.append(price)
    return out


def bought(**raw):
    """AAA 를 사서 가지고 있는 상태."""
    w = Live({"AAA": dip(then={8: 99.6})}, **raw)
    w.at(12)
    assert w.held.get("AAA"), (w.held, w.hub.snapshot()["decision"], w.hub._why)
    return w


def code_of(work):
    try:
        work()
    except AccountError as e:
        return e.code
    return None


# ---------------------------------------------------------------------------
# 시험
# ---------------------------------------------------------------------------
def test_defaults():
    """새 실제 계좌: 꺼짐, 기법 모두 꺼짐, 빈 금액으로는 켤 수 없음"""
    w = Live({"AAA": dip()}, start=False)
    fresh = RealStore(tempfile.mkdtemp(dir=TEMP), now=w.clock)
    check("만들기 전에는 계좌가 없고 파일도 없음", not fresh.exists() and not os.listdir(fresh.root))
    meta = fresh.create("US", {**w.raw})
    raw = fresh.raw_config(AID)
    check("꺼진 상태, 기법 모두 꺼짐", not meta.running and not any(m["on"] for m in raw["methods"].values()))
    check("총액과 1회 최대는 비어 있음", raw["real_limits"]["budget_total"] == 0 and raw["real_limits"]["max_order_amount"] == 0)
    check("비어 있으면 설정이 틀린 것으로 봄", code_of(lambda: fresh.get_config(AID)) == "INVALID")
    again = RealStore(fresh.root, now=w.clock)
    check("다시 읽어도 초안", code_of(lambda: again.get_config(AID)) == "INVALID" and again.raw_config(AID)["rev"] == 1)
    draft = again.raw_config(AID)
    draft["limits"]["position_pct"] = 500
    check("초안이어도 다른 칸은 검사함", code_of(lambda: again.save_config(AID, draft, 1, "시험")) == "INVALID")
    hub = LiveHub(again, w.client, w.data, w.notes, now=w.clock, sleep=w.sleep)
    check("초안은 켤 수 없음", code_of(hub.start_account) == "PREFLIGHT_BLOCKED" and not again.run_state(AID).running)
    check("화면은 초안도 보여 줌", hub.snapshot()["draft"] is True)
    for name in ("copy", "archive", "delete", "reset", "deposit", "withdraw"):
        check(f"실제 계좌에 없는 기능: {name}", code_of(lambda: getattr(again, name)(AID)) == "INVALID")
    w.hub.start_account()
    w.raw["real_limits"]["budget_total"] = 0
    check("한 번 켠 계좌의 총액은 비울 수 없음", code_of(lambda: w.save(w.raw)) == "INVALID")
    check("켠 계좌는 새로 만들 수 없음", code_of(lambda: w.store.create("US")) == "INVALID")


def test_round_trip():
    """사고 팔기: 기록 뒤 전송, 장부와 서버가 같음"""
    w = Live({"AAA": dip(then={8: 99.6, 20: 101.0})})
    order = []
    write, call = storage.append_jsonl, w.server.place
    w.server.place = lambda body: (order.append(("post", body["clientOrderId"])), call(body))[1]

    def spy(path, record, sync=False):
        if path.endswith(("orders.jsonl", "ledger.jsonl")):
            order.append((record["type"], record.get("id"), sync))
        return write(path, record, sync)
    storage.append_jsonl = spy
    live_orders.storage.append_jsonl = spy
    try:
        w.at(12)
    finally:
        storage.append_jsonl = live_orders.storage.append_jsonl = write
    first = next(i for i, x in enumerate(order) if x[0] == "post")
    check("의도를 fsync 로 적은 뒤에 보냄", order[first - 1][:2] == ("intent", order[first][1]) and order[first - 1][2] is True)
    check("주문 기록은 모두 fsync", all(x[2] for x in order if x[0] != "post"))
    check("샀고, 장부와 서버가 같음", w.held == w.true() != {}, (w.held, w.true()))
    pos = w.book.state.positions["AAA"]
    check("한 종목 비중을 넘지 않음", pos.qty * pos.entry_price <= 2_000)
    check("상세 화면: 손절 중", w.hub.snapshot()["protecting"]["on"] and w.hub.snapshot()["holdings"][0]["qty"] == pos.qty)
    w.at(30)
    check("팔았고, 장부와 서버가 비었음", not w.held and not w.true(), (w.held, w.true(), w.bot_orders("SELL")))
    check("번 돈이 장부에 있음", w.book.ledger.realized_pnl > 0)
    check("알림 머리말이 실거래", w.said("[실거래 · 연습] ") and not w.said("[가상"))
    check("서버가 본 위반 없음", not w.server.bad, w.server.bad)
    before = len(w.server.posts)
    w.hub.stop_account()
    w.once()
    w.until(w.clock.now + 600)
    check("끄면 더 사지 않음", len(w.server.posts) == before and not w.hub.run_once()["busy"])


def test_many_symbols():
    """여러 종목: 함께 사고, 자리·총액·1회 최대를 넘지 않음"""
    names = ("AAA", "BBB", "CCC", "DDD", "EEE")
    w = Live({s: dip(5 + i % 2, then={9: 99.6}) for i, s in enumerate(names)}, limits__position_pct=60, limits__max_positions=3)
    w.server.limits = {"order": 5_000, "budget": 10_000, "slots": 3, "cost": lambda s: 99.8}
    w.at(15)
    check("여러 종목을 함께 가짐", 2 <= len(w.held) <= 3, w.held)
    spent = sum(p.qty * p.entry_price for p in w.book.state.positions.values())
    check("총액 안에서만 삼", 0 < spent <= 10_000, spent)
    check("서버가 본 위반 없음", not w.server.bad, w.server.bad)
    check("장부와 서버가 같음", w.held == w.true(), (w.held, w.true()))


def test_partial_fills():
    """부분 체결: 조금씩 적고, 남은 매수는 취소, 최고가·산 날은 이어짐"""
    w = Live({"AAA": dip(then={8: 99.5})})
    w.server.portion = lambda o, left: 3 if o["filled"] < 6 and o["filled_ts"] != w.clock.now else 0
    w.at(12)
    check("체결된 만큼만 장부에", w.held == w.true() == {"AAA": 6}, (w.held, w.true()))
    check("남은 매수는 취소됨", not w.server.open("bot", side="BUY"))
    rows = [e for e in w.store.read_events(AID) if e["type"] == "buy"]
    check("체결마다 한 줄, 번호는 주문:누적", [r["ref"].split(":")[1] for r in rows] == ["3", "6"], rows)
    check("수수료의 합이 서버와 같음", abs(sum(r["fee"] for r in rows) - w.bot_orders("BUY")[0]["amount"] * 0.001) < 1e-4)
    w.server.portion = lambda o, left: 2
    w.data.force["AAA"] = 95.0
    w.until(w.clock.now + 60)
    check("나눠 팔려도 한 번의 매도 주문으로 끝남", not w.held and len(w.bot_orders("SELL")) == 1, (w.held, w.bot_orders("SELL")))


def test_lost_reply():
    """답이 안 옴: 같은 번호·같은 본문으로만 다시 묻고, 한 번만 접수됨"""
    for kind, title in (("lost", "처리됐는데 답이 안 옴"), ("drop", "처리 안 됐는데 답이 안 옴"), ("lost500", "처리됐는데 500"), ("500", "처리 안 됐는데 500"),
                        ("409", "처리하는 중이라는 답")):
        w = Live({"AAA": dip(then={8: 99.6})})
        w.server.faults = [("POST", "/api/v1/orders", kind, 2)]
        w.at(6, 10)
        w.until(w.clock.now + 60)
        keys = {b["clientOrderId"] for _t, b in w.server.posts}
        check(f"{title}: 접수는 번호마다 한 번", not w.server.bad and set(w.server.accepted.values()) <= {1}, (w.server.bad, w.server.accepted))
        check(f"{title}: 장부와 서버가 같음", w.held == w.true() and not w.desk.unsure_symbols(), (w.held, w.true(), keys))
        records, _ = storage.read_jsonl(w.store._path(AID, "orders.jsonl"))
        first = next(r for r in records if r["type"] == "intent")
        check(f"{title}: 뒤늦게 확인된 매수는 취소", any(r["type"] == "ack" and r["id"] == first["id"] and r["late"] for r in records))


def _never_answers(w, processed):
    w.server.faults = [("POST", "/api/v1/orders", "lost" if processed else "drop", 10_000)]


def test_nine_minutes():
    """9분이 지나면 다시 보내지 않고 목록에서 찾음: 없으면 풀고, 있으면 묻기"""
    w = Live({"AAA": dip(low=99.5)})
    _never_answers(w, False)
    w.at(7)
    check("모르면 바로 알림", w.said("접수됐는지 아직 모릅니다"))
    w.at(16)
    posts = [(t, b["clientOrderId"]) for t, b in w.server.posts]
    check("서버에 닿은 것이 없음", not posts and w.desk.orders, posts)
    first = next(iter(w.desk.orders.values()))
    check("9분 뒤에는 다시 보내지 않음", first.lost and first.last_sent - first.ts <= 540)
    snap = w.hub.snapshot()
    check("그동안 잠겨 있음", first.symbol in snap["locks"] and w.said("접수됐는지 토스가 답하지 않아"))
    check("새 번호로 다시 내지 않음", len(w.desk._ids) == 1)
    w.until(w.clock.now + 200)
    check("목록에 두 번 없으면 풀림", first.done and first.status == "NOT_FOUND")

    w = Live({"AAA": dip(low=99.5)})
    w.server.halted.add("AAA")
    _never_answers(w, True)
    w.at(20)
    key = w.server.posts[0][1]["clientOrderId"]
    check("보낸 것은 모두 같은 번호·같은 본문", all(b == w.server.posts[0][1] for _t, b in w.server.posts))
    check("마지막 전송은 9분 안", w.server.posts[-1][0] - w.server.posts[0][0] <= 540)
    asked = [o for o in w.hub.snapshot()["orders"] if o["state"] == "ask"]
    check("비슷한 주문이 있으면 사용자에게 물음", len(asked) == 1 and asked[0]["id"] == key and w.said("화면에서 확인해 주세요"))
    w.server.faults = []
    count = len(w.server.posts)
    w.until(w.clock.now + 120)
    check("답할 때까지 그 종목은 멈춤", len(w.server.posts) == count and "AAA" in w.hub.snapshot()["locks"])
    check("모르는 번호는 거절", code_of(lambda: w.hub.resolve("bt-없음", True)) == "NOT_FOUND")
    check("비슷한 주문이 아닌 것을 고르면 거절", code_of(lambda: w.hub.resolve(key, True, "T999999")) == "INVALID")
    w.reopen()
    check("다시 켜도 물음이 남아 있음", [o["state"] for o in w.hub.snapshot()["orders"]] == ["ask"])
    w.hub.resolve(key, True)
    check("두 번 답하면 이미 끝났다고 알림", code_of(lambda: w.hub.resolve(key, True)) == "RESOLVED")
    w.data.force["AAA"] = 100.5
    w.until(w.clock.now + 60)
    ended = next(o for o in w.server.orders.values() if o["key"] == key)
    check("봇의 주문이면 이어서 관리해 취소", ended["status"] == "CANCELED" and key not in w.desk.orders and w.held == w.true())
    check("서버가 본 위반 없음", not w.server.bad, w.server.bad)


def test_not_ours():
    """비슷한 주문이 사용자의 것이라고 답하면 건드리지 않음"""
    w = Live({"AAA": dip(low=99.5)})
    _never_answers(w, False)
    w.at(6)
    while not w.desk.orders:
        w.once()
    mine = next(iter(w.desk.orders.values()))
    w.server.halted.add("AAA")
    user = w.server.user_order("AAA", "BUY", int(mine.qty), mine.price)
    w.until(w.clock.now + 800)
    check("물음", mine.found is not None and mine.found[0]["order_id"] == user["id"])
    w.hub.resolve(mine.id, False)
    w.server.faults = []
    w.until(w.clock.now + 60)
    check("사용자의 주문은 그대로", user["status"] == "PENDING" and not w.server.bad, w.server.bad)
    check("사용자의 주문이 있는 동안 이 종목은 사지 않음", not w.bot_orders())


def test_reject_after_doubt():
    """답을 모르는 전송 뒤의 거부는 믿지 않고 목록에서 확인"""
    w = Live({"AAA": dip(low=99.5)})
    w.server.halted.add("AAA")
    w.server.faults = [("POST", "/api/v1/orders", "lost", 1)]
    w.at(6)
    while not w.desk.orders:
        w.once()
    order, real = next(iter(w.desk.orders.values())), w.server.place
    w.server.place = lambda body: fail(422, "insufficient-buying-power")
    w.until(w.clock.now + 30)
    check("끝난 것으로 보지 않음", not order.done and order.doubt)
    w.server.place = real
    w.data.force["AAA"] = 101.0
    w.until(w.clock.now + 60)
    check("나중에 확인되어 취소", order.done and order.status == "CANCELED", order.status)


def test_restart_anywhere():
    """주문을 보내기 직전·직후에 꺼짐: 다시 켜면 같은 번호로 확인"""
    for kind, title in (("kill_before", "보냈지만 닿기 전"), ("kill_after", "접수된 직후")):
        w = Live({"AAA": dip(low=99.5)})
        w.server.halted.add("AAA")
        w.server.faults = [("POST", "/api/v1/orders", kind, 1)]
        try:
            w.at(10)
            died = False
        except Killed:
            died = True
        w.reopen()
        order = next(iter(w.desk.orders.values()))
        check(f"{title}: 기록에서 되살아남", died and order.doubt and order.order_id is None)
        w.until(w.clock.now + 60)
        check(f"{title}: 한 번만 접수, 같은 본문", not w.server.bad and w.server.accepted[order.id] == 1)
        check(f"{title}: 확인된 매수는 취소", order.done and order.status == "CANCELED", order.status)
    w = bought()
    qty = w.held
    w.reopen()
    check("다시 켜면 보유와 켜짐이 그대로", w.held == qty and w.hub._is_on(AID))
    w.data.force["AAA"] = 90.0
    w.once()
    w.data.force["AAA"] = 99.6
    w.until(w.clock.now + 30)
    check("다시 켠 뒤 처음 본 가격 하나로는 팔지 않음", w.held == qty and not w.bot_orders("SELL"))
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 40)
    check("다시 켠 뒤에도 손절", not w.held and not w.true())


def test_booked_once():
    """체결을 장부에 적은 직후 꺼져도 두 번 적지 않음"""
    w = Live({"AAA": dip(then={8: 99.6})})
    w.server.portion = lambda o, left: 4 if o["filled"] == 0 else 0
    real = w.store.save_state

    def die(aid):
        if w.store.book(AID).ledger.positions:
            raise Killed
        real(aid)
    w.store.save_state = die
    try:
        w.at(12)
    except Killed:
        pass
    check("상태 파일은 뒤처져 있음", bool(w.true()))
    w.reopen()
    w.until(w.clock.now + 60)
    check("다시 읽어도 수량이 서버와 같음", w.held == w.true() == {"AAA": 4}, (w.held, w.true()))
    refs = [e["ref"] for e in w.store.read_events(AID) if "ref" in e]
    check("같은 체결이 한 번만", len(refs) == len(set(refs)) == 1)


def test_cancel_races():
    """취소: 원래 주문이 끝난 것을 확인, 취소 중 체결, 늦은 취소"""
    w = Live({"AAA": dip(low=99.8)})                        # 살 가격까지는 내려오지 않아 주문만 걸림
    w.at(8)
    order = w.server.open("bot", side="BUY")
    check("매수 주문이 걸려 있음", len(order) == 1)
    w.server.fill_on_cancel = True
    w.hub.pause_buy(AID, True)
    w.once()
    w.until(w.clock.now + 30)
    check("취소하는 사이 체결된 것도 장부에", w.held == w.true() != {}, (w.held, w.true()))
    check("멈춰도 산 종목은 지킴", w.hub.snapshot()["protecting"]["on"])

    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    w.server.cancel_delay = 25
    w.hub.pause_buy(AID, True)
    w.once()
    snap = w.hub.snapshot()["orders"]
    check("취소가 늦으면 끝날 때까지 주문을 들고 있음", [o["state"] for o in snap] == ["canceling"], snap)
    w.until(w.clock.now + 60)
    check("끝난 것을 확인하면 사라짐", not w.desk.orders and not w.server.open("bot"))

    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    w.server.faults = [("POST", "/cancel", "drop", 3)]
    w.hub.pause_buy(AID, True)
    w.until(w.clock.now + 90)
    check("취소의 답이 안 와도 다시 보내 끝냄", not w.server.open("bot") and not w.desk.orders)
    check("서버가 본 위반 없음", not w.server.bad, w.server.bad)


def test_opposite_order():
    """사용자의 반대 주문 때문에 거절(409): 잠그고 알리고, 사용자의 주문은 그대로"""
    w = bought()
    w.server.stock["user"]["AAA"] += 5
    w.data.force["AAA"] = 98.5
    user = w.server.user_order("AAA", "BUY", 1, 50.0)
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    snap = w.hub.snapshot()
    check("팔지 못하고 잠김", w.held == w.true() != {} and "반대 주문" in snap["locks"].get("AAA", ""), snap["locks"])
    check("바로 알림, 손절이 안 된다고 보임", w.said("반대 주문") and not snap["protecting"]["on"])
    check("사용자의 주문은 그대로", user["status"] == "PENDING" and not w.server.bad, w.server.bad)
    w.server.user_cancel(user)
    w.until(w.clock.now + 60)
    check("그 주문이 없어지면 이어서 팖", not w.held and w.server.total() == {"AAA": 5}, (w.held, w.server.total()))


def test_tick():
    """가격 단위 400: 알려 준 단위로 한 번만 다시 냄"""
    w = Live({"AAA": dip(low=99.5)})
    w.server.tick = 0.05
    w.at(7)
    buys = [b for _t, b in w.server.posts if b["side"] == "BUY"]
    check("번호를 바꿔 새 주문으로", len(buys) >= 2 and buys[0]["clientOrderId"] != buys[1]["clientOrderId"])
    check("단위에 맞춘 가격, 비싸지지 않음", abs(float(buys[1]["price"]) / 0.05 - round(float(buys[1]["price"]) / 0.05)) < 1e-6
          and float(buys[1]["price"]) <= float(buys[0]["price"]), buys[:2])
    check("접수됨", len(w.bot_orders("BUY")) >= 1 and not w.server.bad)


def test_two_prices():
    """현재가를 두 번 보고 손절. 튄 가격 하나로는 팔지 않음"""
    w = bought()
    w.data.force["AAA"] = 90.0
    w.once()
    w.data.force["AAA"] = 99.6
    w.until(w.clock.now + 30)
    check("한 번 튄 가격으로는 팔지 않음", w.held == w.true() != {} and not w.bot_orders("SELL"))
    w.data.force["AAA"] = 90.0
    start = w.clock.now
    while w.held and w.clock.now < start + 60:
        w.once()
    check("두 번 이어지면 15초 안에 시장가로 팖", w.clock.now - start <= 15 and w.bot_orders("SELL")[-1]["orderType"] == "MARKET", w.clock.now - start)
    last = w.book.state.last_exit["AAA"]
    check("까닭은 손절, 오늘은 다시 사지 않음", last.reason_code == "STOP_LOSS" and "AAA" in w.book.state.stopped_today)
    w.data.force["AAA"] = 99.0
    w.until(w.clock.now + 300)
    check("다시 사지 않음", not w.held)


def test_stop_not_blocked():
    """손절은 주문 상한·일시 멈춤·틀린 설정에 막히지 않음"""
    w = bought()
    w.book.state.order_times += [int(w.clock.now)] * 300
    w.hub.pause_buy(AID, True)
    path = w.store._path(AID, "account.json")
    broken = json.load(open(path, encoding="utf-8"))
    broken["limits"]["position_pct"] = 500
    json.dump(broken, open(path, "w", encoding="utf-8"))
    w.reopen()
    w.until(w.clock.now + 10)
    check("설정이 틀려도 켜진 채 지킴", w.hub._is_on(AID) and code_of(lambda: w.store.get_config(AID)) == "INVALID")
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 40)
    check("그래도 손절함", not w.held and not w.true(), (w.held, w.hub._why))


def test_config_change():
    """설정: 바꾸면 바로 다시 판단, 틀린 설정이면 걸린 매수를 서버에서 취소"""
    w = Live({"AAA": dip(low=99.8), "BBB": dip(low=99.8)}, bar="5m")
    w.at(11)
    check("두 종목에 주문이 걸림", len(w.server.open("bot")) == 2, w.hub.snapshot()["decision"])
    w.raw["symbols"] = w.raw["symbols"][:1]
    w.save(w.raw)
    w.until(w.clock.now + 10)
    check("뺀 종목의 매수는 다음 바퀴에 취소", [o["symbol"] for o in w.server.open("bot")] == ["AAA"])
    w.raw["methods"]["vwap_reversion"]["on"] = False
    w.save(w.raw)
    w.until(w.clock.now + 10)
    check("기법을 끄면 매수 취소", not w.server.open("bot"))

    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    path = w.store._path(AID, "account.json")
    broken = json.load(open(path, encoding="utf-8"))
    broken["bar"] = "7m"
    json.dump(broken, open(path, "w", encoding="utf-8"))
    w.reopen()
    w.until(w.clock.now + 15)
    check("틀린 설정이면 걸린 매수를 취소", not w.server.open("bot") and not w.desk.orders)


def test_daily_loss():
    """하루 손실: 먼저 멈춤을 저장하고 모두 팔고, 스스로 다시 켜지 않음"""
    w = bought(limits__daily_loss_pct=0.5, guards__stop_loss__params__pct=15)
    w.data.force["AAA"] = 96.0
    w.until(w.clock.now + 40)
    run = w.store.run_state(AID)
    check("멈춤 저장, 모두 팖", not run.running and run.auto_stop["code"] == "DAILY_LOSS" and not w.true(), (run, w.true()))
    check("알림", w.said("자동으로 멈췄습니다"))
    posts = len(w.server.posts)
    w.reopen()
    w.until(w.days[1].open_ts + 900)
    check("재시작해도, 다음 날에도 켜지지 않음", len(w.server.posts) == posts and not w.hub._is_on(AID))
    check("확인 없이 켜면 거절", code_of(w.hub.start_account) == "AUTO_STOPPED")
    w.hub.start_account(acknowledge=True)
    check("확인하면 켜짐", w.hub._is_on(AID))

    w = bought(limits__daily_loss_pct=0.5, guards__stop_loss__params__pct=15)
    w.server.halted.add("AAA")
    w.data.force["AAA"] = 96.0
    w.until(w.clock.now + 30)
    check("파는 중에는 옛 봇도 켤 수 없음", not live_lease.acquire("legacy")[0])
    w.reopen()
    w.server.halted.clear()
    w.until(w.clock.now + 60)
    check("파는 중에 다시 켜지면 새로 팔지 않고 알림", len(w.bot_orders("SELL")) == 1 and w.held == w.true()
          and (not w.held or w.said("손절도 멈춰 있습니다")), (w.held, w.true()))

    w = bought(limits__daily_loss_pct=0.5, guards__stop_loss__params__pct=15)
    w.server.halted.add("AAA")
    w.data.force["AAA"] = 96.0
    w.until(w.clock.now + 30)
    w.hub.stop_account()                                    # 화면의 '팔지 않고 꺼 두기'
    w.until(w.clock.now + 30)
    w.server.halted.clear()
    sold = len(w.bot_orders("SELL"))
    check("파는 중에 끄면 주식은 그대로", w.held == w.true() != {} and not w.store.run_state(AID).auto_stop and sold)
    w.hub.start_account()
    w.until(w.clock.now + 60)
    check("다시 켜면 그때부터 손실을 새로 셈(켜자마자 팔지 않음)", w.hub._is_on(AID) and len(w.bot_orders("SELL")) == sold and w.held, w.store.run_state(AID))
    w.data.force["AAA"] = 92.0
    w.until(w.clock.now + 60)
    check("거기서 다시 한도만큼 내리면 멈춤", w.store.run_state(AID).auto_stop["code"] == "DAILY_LOSS" and not w.true())


def test_unsaved_stop():
    """자동 정지는 저장에 실패해도 멈춤"""
    w = bought(limits__daily_loss_pct=0.5, guards__stop_loss__params__pct=15)
    real = storage.write_json

    def full(path, data):
        if path.endswith("run.json"):
            raise OSError(28, "no space")
        real(path, data)
    storage.write_json = full
    try:
        w.data.force["AAA"] = 96.0
        w.until(w.clock.now + 60)
    finally:
        storage.write_json = real
    check("파일은 켜짐이어도 돌지 않음", w.store.run_state(AID).running and not w.hub._is_on(AID))
    check("저장하지 못했다고 알리고, 그래도 모두 팖", w.said("멈춘 것을 저장하지 못했습니다") and not w.true())


def test_disk_full():
    """디스크 가득: 적지 못한 주문은 보내지 않고, 풀리면 장부를 맞춤"""
    w = Live({"AAA": dip(low=99.8, then={20: 99.5})})
    w.at(8)
    real = storage.append_jsonl

    def full(path, record, sync=False):
        raise OSError(28, "no space")
    posts = len(w.server.posts)
    storage.append_jsonl = full
    try:
        w.at(24)
        check("적지 못하는 동안 새 주문을 보내지 않음", len(w.server.posts) == posts, len(w.server.posts))
        check("멈추지는 않고 알림", w.hub._is_on(AID) and w.said("저장 공간"))
    finally:
        storage.append_jsonl = real
    w.until(w.clock.now + 30)
    check("풀리면 그사이 체결을 장부에", w.held == w.true() != {}, (w.held, w.true()))
    w.reopen()
    check("다시 읽어도 같음", w.held == w.true() and not w.desk.unsaved)


def test_broken_files():
    """깨진 기록: 마지막 줄은 버리고 이어 감, 중간이면 잠그고 멈춤"""
    w = Live({"AAA": dip(low=99.5)})
    w.server.halted.add("AAA")
    w.at(8)
    path = w.store._path(AID, "orders.jsonl")
    key = next(iter(w.desk.orders))
    lines = open(path, "rb").read().split(b"\n")
    ack = next(i for i, line in enumerate(lines) if b'"ack"' in line and key.encode() in line)
    open(path, "wb").write(b"\n".join(lines[:ack]) + b"\n" + lines[ack][:20])
    w.reopen()
    order = w.desk.orders[key]
    check("확인 줄이 깨졌으면 모르는 주문으로", order.doubt and order.order_id is None)
    w.until(w.clock.now + 60)
    check("같은 번호로 확인되어 정리됨", order.done and not w.server.bad and w.server.accepted[key] == 1)

    raw = open(path, "rb").read().split(b"\n")
    open(path, "wb").write(b"\n".join([raw[0][:10], *raw[1:]]))
    w.reopen()
    w.once()
    run = w.store.run_state(AID)
    check("중간이 깨지면 자동 정지", not run.running and run.auto_stop["code"] == "CORRUPT", run)
    check("켤 수 없음", code_of(lambda: w.hub.start_account(acknowledge=True)) == "PREFLIGHT_BLOCKED")

    w = bought()
    open(w.store._path(AID, "ledger.jsonl"), "w").close()
    w.reopen()
    w.once()
    check("주문은 있는데 장부가 비면 잠금", w.store.run_state(AID).auto_stop["code"] == "CORRUPT")
    check("화면 문장에 파일 이름이 없음", not re.search(r"\.jsonl|\.json|Error|\\\\", json.dumps(w.hub.snapshot(), ensure_ascii=False)))

    w = bought()
    path = w.store._path(AID, "ledger.jsonl")
    raw = open(path, "rb").read()
    open(path, "wb").write(b"{" + raw[5:])
    w.reopen()
    check("장부가 깨져도 화면은 열림", w.hub.snapshot()["run"]["running"] in (True, False))
    w.once()
    check("깨진 장부로는 매매하지 않음", w.store.run_state(AID).auto_stop["code"] == "CORRUPT" and w.hub.snapshot()["reason"])
    check("실제 계좌에 할 수 없는 일(지우기)을 권하지 않음", "토스 앱에서" in w.hub.snapshot()["error"] and "지울" not in w.hub.snapshot()["error"],
          w.hub.snapshot()["error"])


def test_user_stock():
    """사용자가 가진 종목: 사지 않고, 함께 쓰기를 켜면 봇이 산 만큼만 팖"""
    w = Live({"AAA": dip(then={8: 99.6, 20: 98.9}), "BBB": dip(then={8: 99.6})}, start=False)
    w.server.stock["user"]["AAA"] = 7
    w.hub.start_account()
    w.at(12)
    snap = w.hub.snapshot()
    row = next(r for r in snap["decision"]["symbols"] if r["symbol"] == "AAA")
    check("직접 가진 종목은 사지 않음", "AAA" not in w.held and "BBB" in w.held and row["reason_code"] == "USER_HOLDING", (w.held, row["reason"]))
    check("화면에 직접 가진 수량", snap["user_holdings"] == {"AAA": 7})
    w.raw["real_limits"]["allow_shared_symbols"] = True
    w.save(w.raw)
    w.at(40)
    mine = w.held.get("AAA", 0)
    check("허락하면 삼", mine > 0, w.held)
    w.data.force.update(AAA=90.0, BBB=90.0)
    w.until(w.clock.now + 60)
    check("봇이 산 만큼만 팖", not w.held and w.server.total() == {"AAA": 7} and not w.server.bad, (w.server.total(), w.server.bad))


def test_sold_outside():
    """사용자가 봇의 주식을 직접 팜: 두 번 확인하고 기록을 맞춤. 늦은 보유 조회에는 속지 않음"""
    w = bought()
    w.server.lag = 40
    w.until(w.clock.now + 200)
    check("보유 조회가 늦어도 그대로", w.held == w.true() and not w.said("직접 파신"))
    w.server.lag = 0
    qty = int(w.held["AAA"])
    w.server.stock["bot"]["AAA"] -= 5
    w.until(w.clock.now + 45)
    check("한 번으로는 고치지 않음", w.held == {"AAA": qty})
    w.until(w.clock.now + 120)
    check("두 번 확인한 뒤 맞춤", w.held == {"AAA": qty - 5} and w.said("직접 파신"), w.held)
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    check("남은 만큼만 팖", not w.held and not w.server.total() and not w.server.bad, w.server.bad)


def test_sold_while_resting():
    """익절 주문이 걸려 있는 동안 사용자가 봇의 주식 일부를 팜: 주문이 끝나기를 기다리지 않고 10분 뒤 기록을 맞춤"""
    w = Live({"AAA": dip(then={8: 99.6, 12: 99.9})})        # VWAP 보다 조금 높아 익절 주문이 걸린 채로 있음
    w.at(15)
    qty, order = int(w.held["AAA"]), w.server.open("bot", "AAA", "SELL")
    check("익절 주문이 걸려 있음", len(order) == 1 and order[0]["quantity"] == qty, order)
    w.server.user_cancel(order[0])                          # 앱에서 봇의 주문을 취소하고 5주를 직접 팜
    w.server.stock["bot"]["AAA"] -= 5
    w.until(w.clock.now + 300)
    order = w.server.open("bot", "AAA", "SELL")
    check("다시 거는 주문은 실제로 있는 만큼만", len(order) == 1 and order[0]["quantity"] == qty - 5, order)
    check("그 주문이 방금 체결된 것일 수 있어 바로 고치지는 않음", w.held == {"AAA": qty}, w.held)
    w.until(w.clock.now + 480)
    check("주문이 걸려 있어도 기록이 맞음", w.server.open("bot", "AAA", "SELL") and w.held == {"AAA": qty - 5} == w.true() and w.said("직접 파신"),
          (w.held, w.true()))
    check("서버가 본 위반 없음", not w.server.bad, w.server.bad)

    w = Live({"AAA": dip(then={8: 99.6, 12: 99.9})})        # 고치는 바로 그때 봇의 익절 주문도 3주 체결됨
    w.at(15)
    order = w.server.open("bot", "AAA", "SELL")[0]
    w.server.user_cancel(order)
    w.server.stock["bot"]["AAA"] -= 5
    w.until(w.clock.now + 90)
    answer, sold = w.server.answer, []

    def fill_unseen(method, path, params, body):
        since = w.hub._short.get("AAA")
        if path.endswith("/holdings") and since and w.clock.now - since[0] >= 598 and not sold:
            sold.append(w.server.open("bot", "AAA", "SELL")[0])
            w.server.fill(sold[0], 3)
        return answer(method, path, params, body)
    w.server.answer = fill_unseen
    w.until(w.clock.now + 1500)                             # 체결을 보면 처음부터 다시 10분을 셉니다
    check("봇이 판 3주를 사용자가 판 것으로 겹쳐 세지 않음", sold and w.held == {"AAA": qty - 8} == w.true() and not w.hub.snapshot()["orders"][1:],
          (w.held, w.true(), w.hub.snapshot()["orders"]))
    check("장부의 현금도 맞음", abs(w.book.state.cash - (w.raw["real_limits"]["budget_total"] + w.server.cash - 1_000_000.0 + 5 * 99.9)) < 5,
          (w.book.state.cash, w.server.cash))


def test_order_bigger_than_book():
    """사용자가 봇의 주식을 팔고 조금 다시 사서, 걸린 매도 주문이 고친 기록보다 커짐: 먼저 취소하고 맞는 수량으로 다시 냄"""
    w = Live({"AAA": dip(then={8: 99.6, 12: 99.9})})
    w.at(15)
    qty = int(w.held["AAA"])
    w.server.user_cancel(w.server.open("bot", "AAA", "SELL")[0])
    w.server.stock["bot"]["AAA"] -= 5
    w.until(w.clock.now + 70)
    while w.hub._held_at < w.clock.now - 5:                 # 보유를 방금 본 때까지
        w.once()
    w.server.stock["user"]["AAA"] += 3
    w.server.user_cancel(w.server.open("bot", "AAA", "SELL")[0])
    w.until(w.clock.now + 120)
    big = w.server.open("bot", "AAA", "SELL")
    check("고치기 전: 팔 수 있는 만큼 주문이 걸림", big and big[0]["quantity"] == qty - 2 and w.held == {"AAA": qty}, (big, w.held))
    w.until(w.clock.now + 700)
    now = w.server.open("bot", "AAA", "SELL")
    check("고친 뒤: 큰 주문은 없고 봇의 수량만큼만", w.held == {"AAA": qty - 5} and len(now) == 1 and now[0]["quantity"] == qty - 5, (now, w.held))
    w.data.force["AAA"] = 110.0
    w.until(w.clock.now + 90)
    check("다 팔려도 직접 산 3주는 그대로", not w.held and w.server.total() == {"AAA": 3} and not w.hub.snapshot()["locks"], (w.held, w.server.total()))


def test_unseen_fill():
    """걸린 주문이 체결됐는데 그 내용을 읽지 못하는 동안에는, 계좌에 적게 있어도 직접 판 것으로 보지 않음"""
    w = Live({"AAA": dip(then={8: 99.6, 12: 99.9})})
    w.at(15)
    qty, order = int(w.held["AAA"]), w.server.open("bot", "AAA", "SELL")[0]
    w.server.chaos = lambda method, path: "500" if method == "GET" and re.search(r"/orders/T", path) else None
    w.server.fill(order, 8)
    w.until(w.clock.now + 900)
    check("확인될 때까지 기록을 바꾸지 않음", w.held == {"AAA": qty} and not w.said("직접 파신"), w.held)
    w.server.chaos = None
    w.until(w.clock.now + 60)
    check("확인되면 봇이 판 것으로 적음", w.held == w.true() == {"AAA": qty - 8} and w.store.read_events(AID)[-1]["type"] == "sell"
          and not w.said("직접 파신"), (w.held, w.store.read_events(AID)[-1]))


def test_sold_then_bought_back():
    """급락 때 봇보다 먼저 직접 팔고, 조금 뒤 같은 종목을 직접 다시 삼: 봇이 그 주식을 팔지 않음"""
    for back, resting in ((20, False), (20, True), (45, False)):
        w = bought(**({} if resting else {"methods__vwap_reversion__params__m_pct": 3.0}))
        w.until(w.clock.now + 130)
        qty = int(w.held["AAA"])
        for o in w.server.open("bot", "AAA"):               # 걸려 있던 익절 주문을 앱에서 취소하고 팜
            w.server.user_cancel(o)
        w.data.force["AAA"] = 90.0
        w.server.stock["bot"]["AAA"] = 0
        w.until(w.clock.now + back)
        w.server.stock["user"]["AAA"] = qty + 5
        w.until(w.clock.now + 400)
        name = f"{back}초 뒤 다시 삼" + (", 익절 주문이 걸려 있었음" if resting else "")
        check(f"{name}: 직접 산 주식은 그대로", w.server.stock["user"]["AAA"] == qty + 5 and not w.bot_orders("SELL")[resting:]
              and not w.server.bad, (w.server.stock, w.bot_orders("SELL")))
        check(f"{name}: 기록을 비우고, 오늘은 다시 사지 않음", not w.held and w.said("직접 파신") and not w.book.memo["exits"]
              and len(w.bot_orders("BUY")) == 1, (w.held, w.notes.sent[-2:], w.bot_orders("BUY")))
    w.server.stock["user"]["AAA"] = 0
    w.until(w.clock.now + 200)
    row = w.hub.snapshot()["decision"]["symbols"][0]
    check("다시 산 것도 다 팔면: 오늘은 봇이 사지 않는 까닭을 보여 줌", "직접 판 종목" in row["reason"] and len(w.bot_orders("BUY")) == 1, row["reason"])


def test_slow_holdings():
    """산 뒤 보유와 매도 가능 수량이 몇 분 늦게 보임: 직접 판 것으로 보지 않고, 보이면 지킴"""
    w = Live({"AAA": dip(then={8: 99.6})}, methods__vwap_reversion__params__m_pct=3.0)
    w.server.lag = 300
    sellable = w.server.sellable
    w.server.sellable = lambda s: 0 if w.clock.now < DAYS[0].open_ts + 14 * 60 else sellable(s)
    w.at(13)
    check("산 종목이 기록에서 사라지지 않음", w.held == w.true() != {} and not w.said("직접 파신"), (w.held, w.true()))
    w.server.sellable, w.data.force["AAA"] = sellable, 90.0
    w.until(w.clock.now + 900)
    check("보이기 시작하면 손절도 됨", not w.held and not w.true() and not w.server.bad, (w.held, w.true()))

    w = Live({"AAA": dip(then={8: 99.6})}, methods__vwap_reversion__params__m_pct=3.0)
    w.server.lag, w.server.sellable = 86400, lambda s: 0
    w.at(30)
    check("10분이 지나도 안 보이면 짐작하지 않고 물음", w.held == w.true() != {} and w.book.memo["locks"] == {"AAA": "MISMATCH"}, w.book.memo["locks"])

    w = Live({"AAA": dip(then={8: 99.6})}, methods__vwap_reversion__params__m_pct=3.0)
    w.server.lag, w.server.sellable = 400, lambda s: 0
    while not w.held:
        w.once()
    w.book.memo["full"]["AAA"] = [w.book.state.positions["AAA"].entry_ts - 600, 99.0]     # 앞서 샀던 것을 다 본 기록이 남아 있음
    w.until(w.clock.now + 300)
    check("예전에 본 수량으로 새로 산 것을 판단하지 않음", w.held == w.true() != {} and not w.said("직접 파신"), (w.held, w.true()))

    w = bought(methods__vwap_reversion__params__m_pct=3.0)  # 팔고 곧 다시 샀는데, 팔기 전의 보유 → 판 뒤의 보유가 차례로 늦게 보임
    now, qty = w.clock.now, int(w.held["AAA"])
    w.book.memo["full"].clear()
    w.book.state.last_exit["AAA"] = LastExit("vwap_reversion", 99.9, int(now) - 330, w.days[0].date, 0, "TAKE_PROFIT")
    w.server.lag, w.server.sellable = 400, lambda s: 0
    w.server.history = [(now - 1000, {"AAA": qty + 9}), (now - 320, {}), (now - 10, {"AAA": qty})]
    w.until(w.clock.now + 450)
    check("팔기 전의 보유를 새로 산 것으로 착각하지 않음", w.held == w.true() == {"AAA": qty} and not w.said("직접 파신"), (w.held, w.true()))
    w.until(w.clock.now + 400)
    check("충분히 지난 뒤에는 다 본 것으로 적음", w.book.memo["full"].get("AAA", [0, 0])[1] == qty, w.book.memo["full"])


def test_take_over():
    """봇에서 빼기: 걸린 주문을 취소하고, 주식은 그대로 두며, 그 뒤로 봇이 건드리지 않음"""
    w = Live({"AAA": dip(then={8: 99.6, 12: 99.9}), "BBB": dip(then={8: 99.6})}, methods__vwap_reversion__params__m_pct=0.4)
    w.at(15)
    qty, other = int(w.held.get("AAA", 0)), int(w.held.get("BBB", 0))
    check("두 종목을 가지고 있고 익절 주문이 걸려 있음", qty and other and w.server.open("bot", "AAA", "SELL"), (w.held, w.server.open("bot")))
    check("가지지 않은 종목은 뺄 수 없음", code_of(lambda: w.hub.take_over("ZZZ")) == "NOT_FOUND")
    before = len(w.bot_orders("SELL"))
    w.hub.take_over("AAA")
    check("걸린 주문을 취소하고 기록에서 뺌", w.held == {"BBB": other} and not w.server.open("bot", "AAA"), (w.held, w.server.open("bot")))
    check("주식은 토스 계좌에 그대로", w.true()["AAA"] == qty and len(w.bot_orders("SELL")) == before, w.server.stock)
    line = w.store.read_events(AID)[-1]
    check("장부에는 지금 가격에 판 것으로 적고 까닭을 남김", line["type"] == "adjust" and line["qty"] == qty and "직접 관리" in line["reason"], line)
    check("알리지는 않고 기록만", any(e["type"] == "TAKEN_OVER" for e in w.hub.events.read(20, AID)) and not w.said("봇에서 뺐습니다"))
    w.data.force["AAA"], w.data.force["BBB"] = 60.0, 60.0
    w.until(w.clock.now + 120)
    check("크게 떨어져도 뺀 종목은 팔지 않고, 다른 종목은 손절", w.true() == {"AAA": qty} and not w.held and not w.server.bad, (w.true(), w.server.bad))
    del w.data.force["AAA"], w.data.force["BBB"]
    w.until(w.clock.now + 900)
    check("뺀 종목은 다시 사지 않음", w.true().get("AAA") == qty and not [o for o in w.bot_orders("BUY") if o["symbol"] == "AAA"][1:], w.true())

    w = bought()                                            # 꺼 둔 채로, 그 뒤 서버가 다시 켜짐
    qty = int(w.held["AAA"])
    w.hub.stop_account()
    w.until(w.clock.now + 60)
    items = {i["id"]: i for i in w.hub.preflight()}
    check("켜기 전 점검이 남은 종목을 알려 줌", items["kept"]["level"] == "warn" and f"예시(AAA) {qty}주" in items["kept"]["text"], items.get("kept"))
    w.hub.take_over("AAA")
    w.reopen()
    check("꺼져 있어도 되고, 서버가 다시 켜져도 그대로", not w.held and w.true() == {"AAA": qty} and "kept" not in {i["id"] for i in w.hub.preflight()}, w.held)

    w = Live({"AAA": dip(then={8: 99.6, 12: 99.9})})        # 서버가 다시 켜진 직후, 걸려 있던 익절 주문이 일부 체결돼 있었음
    w.at(15)
    qty, w.server.fee_later = int(w.held["AAA"]), True
    w.server.fill(w.server.open("bot", "AAA", "SELL")[0], 8)
    w.reopen()
    w.hub.take_over("AAA")
    sold, out = w.store.read_events(AID)[-2:]
    check("체결된 만큼은 판 것으로, 나머지만 뺌", (sold["type"], sold["qty"], out["type"], out["qty"]) == ("sell", 8, "adjust", qty - 8)
          and w.true() == {"AAA": qty - 8}, (sold, out))
    check("토스가 수수료를 아직 모르면 설정의 수수료로 적음", abs(sold["fee"] - sold["qty"] * sold["price"] * 0.001) < 0.001, sold)

    w = bought()                                            # 모두 팔고 멈추는 중에 뺌
    w.server.halted.add("AAA")
    w.hub.sell_all_stop()
    w.hub.take_over("AAA")
    w.until(w.clock.now + 60)
    check("팔려던 표시도 지우고, 남은 것이 없으니 멈춤", not w.held and not w.hub._is_on(AID) and not w.store.run_state(AID).sell_now
          and not w.book.memo["exits"], (w.held, w.store.run_state(AID)))

    w = Live({"AAA": dip()})                                # 산 직후(아직 토스 보유를 다시 읽기 전)에 뺌
    while not w.held and w.clock.now < w.days[0].open_ts + 3600:
        w.until(w.clock.now + 5)
    qty = int(w.held.get("AAA", 0))
    check("산 직후라 읽어 둔 보유에는 아직 없음", qty and not (w.hub._held or {}).get("AAA"), (w.held, w.hub._held))
    w.hub.take_over("AAA")
    w.until(w.clock.now + 10)
    check("바로 직접 가진 수량으로 보임", w.hub.snapshot()["user_holdings"] == {"AAA": qty}, w.hub.snapshot()["user_holdings"])

    w = bought()                                            # 손절 주문이 접수됐는지 모르는 동안
    _never_answers(w, True)
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 20)
    check("확인 중인 주문이 있으면 기다리게 함", code_of(lambda: w.hub.take_over("AAA")) == "BUSY" and w.held, (w.held, w.hub.snapshot()["orders"]))


def test_lock_without_stock():
    """수량이 맞지 않아 잠긴 사이 다 팔리면 잠금이 남지 않음"""
    w = bought()
    w.book.memo["locks"]["AAA"] = "MISMATCH"
    w.book.memo["locks"]["ZZZ"] = "MISMATCH"
    w.until(w.clock.now + 130)
    check("잠금이 모두 풀림", not w.book.memo["locks"] and w.held, w.book.memo["locks"])


def test_unknown_prices():
    """시세를 모름: 사지 않고, 가진 종목은 알림. Yahoo 시세로는 판단하지 않음"""
    w = Live({"AAA": dip()})
    w.data.sources = "yahoo"
    w.at(15)
    check("토스 시세가 아니면 사지 않음", not w.server.posts)
    w = Live({"AAA": dip()})
    w.data.day_source = "rule"
    w.at(15)
    check("장 운영을 토스에서 확인하지 못하면 사지 않음", not w.server.posts)
    w = Live({"AAA": dip()})
    w.server.chaos = lambda m, p: "500" if "holdings" in p else None
    w.at(15)
    check("보유를 모르면 사지 않음", not w.server.posts)
    w = Live({"AAA": dip()})
    w.server.chaos = lambda m, p: "500" if "buying-power" in p else None
    w.at(15)
    check("살 수 있는 돈을 모르면 사지 않음", not w.server.posts and any("살 수 있는 돈" in t for t in w.hub._why.values()), w.hub._why)
    w = bought()
    w.data.quiet.add("AAA")
    w.data.down.add("AAA")
    w.until(w.clock.now + 300)
    guard = w.hub.snapshot()["protecting"]
    check("가진 종목의 시세가 없으면 알림", w.said("손절을 확인하지 못하고") and not guard["on"])
    check("알림과 화면이 종목을 이름으로 부름", w.said("예시(AAA): 토스 시세를") and "예시" in guard["text"] and "AAA" not in guard["text"],
          (w.notes.sent[-1:], guard))
    check("모르는 것을 이유로 팔지 않음", w.held == w.true() != {})


def test_guard_words():
    """화면의 손절 한 줄: 손절을 하지 못하는 동안에는 된다고 하지 않음"""
    def guard(w):
        return w.hub.snapshot()["protecting"]

    def late(w, price):                                     # 토스가 1분 반 지난 체결가만 주고 1분봉은 오지 않음
        w.data.last_prices = lambda symbols, *_: {s: Quote(price, int(w.clock.now) - 90) for s in symbols}
        w.data.minute_bars = lambda *a, **k: {}
        w.hub._feed.minutes.clear()
    w = bought()
    check("평소", guard(w)["on"] and "5초마다" in guard(w)["text"], guard(w))
    late(w, 90.0)
    w.until(w.clock.now + 300)
    check("손절가 아래의 늦은 시세: 팔지 않고 알림", w.held == w.true() != {} and w.said("제때 받지 못해") and not guard(w)["on"]
          and "제때" in guard(w)["text"], guard(w))
    w = bought()
    late(w, 99.6)
    w.until(w.clock.now + 300)
    check("거래가 뜸할 뿐이면 알리지 않음", guard(w)["on"] and not w.said("제때 받지 못해"), guard(w))
    stuck = int(w.clock.now)                                # 토스가 같은 체결만 계속 줌(뜸한 것인지 멈춘 것인지 알 수 없음)
    w.data.last_prices = lambda symbols, *_: {s: Quote(99.6, stuck) for s in symbols}
    w.until(stuck + 200)
    check("새 체결이 없으면 화면에", guard(w)["on"] and "3분 넘게 새 체결이 없습니다" in guard(w)["text"] and not w.said("새 체결이 없습니다"), guard(w))
    w.until(stuck + 3 * 3600)
    check("10분이 넘으면 하루 한 번 알림", len(w.said("10분 넘게 새 체결이 없습니다")) == 1 and w.held, w.notes.sent[-3:])

    w = bought()
    w.server.refuse["AAA"] = "stock-restricted"
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    check("토스가 매도를 거절하면", not guard(w)["on"] and "팔리지 않음" in guard(w)["text"], guard(w))
    w.server.refuse.clear()
    w.until(w.clock.now + 90)
    check("팔리면 원래대로", not w.held and guard(w)["on"], guard(w))

    w = bought()
    w.server.halted.add("AAA")                              # 주문은 접수되는데 체결되지 않음(거래정지 등)
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    check("방금 낸 매도는 체결을 기다림", guard(w)["on"] and w.held, guard(w))
    w.until(w.clock.now + 90)
    check("매도가 접수만 되고 체결되지 않으면", not guard(w)["on"] and "팔리지 않음" in guard(w)["text"] and w.said("아직 다 체결되지 않았습니다"), guard(w))
    w.server.halted.clear()
    w.until(w.clock.now + 30)
    check("체결되면 원래대로", not w.held and guard(w)["on"], guard(w))

    w, real = bought(), (storage.append_jsonl, storage.write_json)

    def full(*args, **_kw):
        raise OSError(28, "no space")
    storage.append_jsonl = storage.write_json = full
    try:
        w.until(w.clock.now + 90)
        check("저장 공간이 가득 차면", not guard(w)["on"] and "저장 공간" in guard(w)["text"] and w.held, guard(w))
    finally:
        storage.append_jsonl, storage.write_json = real
    w.until(w.clock.now + 30)
    check("저장되면 원래대로", guard(w)["on"] and w.held == w.true(), guard(w))

    w, place, seen = bought(), None, []
    place = w.server.place

    def watched(body):                                      # 주문을 보내고 답을 기다리는 사이에 화면이 읽음
        seen.append(w.hub.snapshot())
        return place(body)
    w.server.place = watched
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    check("보내는 중인 주문은 잠김이 아님", seen and not w.held and all(s["protecting"]["on"] and not s["locks"] and s["orders"][0]["state"] == "sending"
                                                               for s in seen), [(s["protecting"], s["locks"]) for s in seen])


def _other_account(w, stock=20, name="other-id"):
    """순번은 같고 번호가 다른 토스 계좌의 키로 바꿈. 그 계좌에는 사용자가 같은 종목을 직접 가지고 있음."""
    if w.server.account_no == SECRETS[3]:
        w.mine = w.server.stock
        w.server.account_no, w.server.stock = "77788899900", {"user": Counter(AAA=stock), "bot": Counter()}
    w.client_id = name
    w.client.configure(name, SECRETS[1], SECRETS[2])


def _my_account(w, name="client-id"):
    w.server.account_no, w.server.stock, w.client_id = SECRETS[3], getattr(w, "mine", w.server.stock), name
    w.client.configure(name, SECRETS[1], SECRETS[2])


def test_other_account():
    """토스 키가 다른 계좌의 것으로 바뀌면 그 계좌를 보지도 주문하지도 않고 멈춤"""
    asks = ("GET", "/api/v1/accounts")
    for how in ("켜진 채", "서버가 꺼진 사이", "꺼 둔 사이"):
        w = bought()
        qty = w.held["AAA"]
        if how == "꺼 둔 사이":
            w.hub.stop_account()
            w.until(w.clock.now + 30)
        w.server.posts.clear()
        _other_account(w)
        w.data.force["AAA"] = 90.0
        if how == "서버가 꺼진 사이":
            w.reopen()
        if how == "꺼 둔 사이":
            check(f"{how}: 켤 수 없음", code_of(lambda: w.hub.start_account()) == "PREFLIGHT_BLOCKED")
        w.until(w.clock.now + 900)
        run = w.store.run_state(AID)
        check(f"{how}: 직접 가진 주식을 팔지 않고 봇의 기록도 그대로", w.server.stock["user"]["AAA"] == 20 and not w.server.posts and w.held == {"AAA": qty},
              (w.server.stock, w.server.posts, w.held))
        if how != "꺼 둔 사이":
            check(f"{how}: 멈추고 까닭을 알림", not run.running and run.auto_stop["code"] == "OTHER_ACCOUNT" and len(w.said("다른 계좌의 것으로 바뀌었습니다")) == 1,
                  (run, w.notes.sent[-3:]))
        item = next(i for i in w.hub.preflight() if i["id"] == "account")
        check(f"{how}: 점검이 막고 할 일을 말함", item["level"] == "block" and "원래 계좌의 키로" in item["text"], item)
        w.book.memo["locks"]["AAA"] = "MISMATCH"
        check(f"{how}: 이 계좌를 보고 수량을 맞추지 않음", code_of(lambda: w.hub.match_holdings("AAA")) == "BUSY" and w.held == {"AAA": qty}, w.held)
        w.book.memo["locks"].clear()
        _my_account(w)
        w.hub.start_account(AID, True)
        w.until(w.clock.now + 60)
        check(f"{how}: 원래 키로 되돌려 켜면 이어서 손절", not w.held and w.server.sold["AAA"] == qty and w.server.posts, (w.held, w.server.sold))

    w = bought()
    sellable = w.hub._sellable

    def swap(*args):                                        # 팔 수량을 확인하고 주문을 내기 직전에 키가 바뀜
        found = sellable(*args)
        _other_account(w)
        return found
    w.hub._sellable = swap
    w.server.posts.clear()
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 120)
    check("바퀴를 도는 사이에 바뀌어도 그 계좌로 주문이 나가지 않음", not w.server.posts and w.server.stock["user"]["AAA"] == 20 and w.held, w.server.posts)

    for how, w in (("산 종목이 있을 때", bought()), ("산 것이 없을 때", Live({"AAA": dip()}))):
        w.hub.stop_account()
        w.until(w.clock.now + 30)
        preflight = w.hub.preflight

        def swap_after():                                   # 점검을 마친 바로 뒤에 키가 바뀜
            found = preflight()
            _other_account(w)
            return found
        w.hub.preflight = swap_after
        check(f"{how} 점검하는 사이에 바뀌면 켜지 않음", bool(w.held) == (how == "산 종목이 있을 때") and code_of(lambda: w.hub.start_account()) == "PREFLIGHT_BLOCKED"
              and not w.store.run_state(AID).running, w.store.run_state(AID))
        w.hub.preflight = preflight

    w = Live({"AAA": [100.0] * 390})
    w.at(5)
    _other_account(w, stock=0)
    w.until(w.clock.now + 60)
    stop = w.store.run_state(AID).auto_stop
    check("산 것이 없어도 점검 없이 이어서 매매하지 않음", stop and stop["code"] == "OTHER_ACCOUNT" and "점검한 뒤" in stop["text"], stop)
    item = next(i for i in w.hub.preflight() if i["id"] == "account")
    check("산 것이 없으면 점검은 알리기만 함", item["level"] == "warn" and "다른 토스 계좌" in item["text"], item)
    w.hub.start_account(AID, True)
    w.until(w.clock.now + 60)
    asked = w.server.calls[asks]
    w.reopen()
    w.until(w.clock.now + 60)
    check("켜면 이 계좌로 이어 감", w.hub._is_on(AID) and w.hub.snapshot()["protecting"]["on"] and w.server.calls[asks] == asked, w.store.run_state(AID))


def test_lost_owner():
    """어느 토스 계좌의 기록인지 적어 둔 표시(owner.json)가 없거나 깨짐: 마지막 주문을 보낸 키면 다시 적고 이어서 하고, 아니면 짐작하지 않고 멈춤"""
    def mark(w):
        return w.store._path(AID, "owner.json")

    def account(w):
        return next(i for i in w.hub.preflight() if i["id"] == "account")
    for how, content in (("없음", None), ("깨짐", b'{"keys": "'), ("다른 모양", b'{"keys": 1}')):
        def lose(w):
            os.remove(mark(w))
            if content is not None:
                with open(mark(w), "wb") as f:
                    f.write(content)

        w = bought()
        qty = w.held["AAA"]
        lose(w)
        w.reopen()
        w.data.force["AAA"] = 85.0
        w.until(w.clock.now + 60)
        check(f"{how}: 마지막 주문을 보낸 키 그대로면 이어서 손절하고 다시 적어 둠", not w.held and w.server.sold["AAA"] == qty and w.hub._is_on(AID)
              and set(storage.read_json(mark(w))) == {"keys", "salt", "account"}, (w.held, w.store.run_state(AID)))

        w = bought()
        lose(w)
        w.reopen()
        _other_account(w)
        w.server.posts.clear()
        w.data.force["AAA"] = 85.0
        w.until(w.clock.now + 600)
        run = w.store.run_state(AID)
        check(f"{how}: 다른 키면 팔지 않고 멈춰 알림", not run.running and run.auto_stop["code"] == "ACCOUNT_UNKNOWN" and not w.server.posts
              and w.held == {"AAA": qty} and w.server.stock["user"]["AAA"] == 20 and len(w.said("견줄 기록이 없습니다")) == 1, (run, w.server.posts, w.notes.sent[-3:]))
        item = account(w)
        check(f"{how}: 점검이 막고 할 일을 말함", item["level"] == "block" and "마지막으로 주문할 때 쓰던 키로" in item["text"] and "봇에서 빼기" in item["text"], item)
        check(f"{how}: 켤 수 없음", code_of(lambda: w.hub.start_account(AID, True)) == "PREFLIGHT_BLOCKED")
        _my_account(w)
        w.hub.start_account(AID, True)
        w.until(w.clock.now + 60)
        check(f"{how}: 마지막으로 주문할 때 쓰던 키로 되돌려 켜면 이어서 손절", not w.held and w.server.sold["AAA"] == qty, (w.held, w.server.sold))

        w = bought()
        w.hub.stop_account()
        w.until(w.clock.now + 30)
        lose(w)
        w.reopen()
        _other_account(w)
        w.hub.take_over("AAA")
        w.hub.start_account()
        w.until(w.clock.now + 60)
        w.reopen()
        w.until(w.clock.now + 60)
        check(f"{how}: 봇의 기록을 비우면 이 계좌로 켤 수 있고 다시 적어 둠", w.hub._is_on(AID) and w.hub.snapshot()["protecting"]["on"]
              and set(storage.read_json(mark(w))) == {"keys", "salt", "account"}, w.store.run_state(AID))

        w = Live({"AAA": [100.0] * 390})                    # 아직 한 번도 주문하지 않아 견줄 것이 없음
        w.at(5)
        lose(w)
        w.reopen()
        w.until(w.clock.now + 60)
        stop = w.store.run_state(AID).auto_stop
        check(f"{how}: 산 것이 없어도 점검 없이 이어서 매매하지 않음", stop and stop["code"] == "ACCOUNT_UNKNOWN" and "점검한 뒤" in stop["text"], stop)
        w.hub.start_account(AID, True)
        w.until(w.clock.now + 60)
        check(f"{how}: 켜면 지금 계좌로 이어 감", w.hub._is_on(AID) and w.hub.snapshot()["protecting"]["on"], w.store.run_state(AID))

    w = Live({"AAA": dip(low=99.5)})                        # 걸어 둔 매수만 있고 산 것은 없음
    w.server.halted.add("AAA")
    w.at(7)
    resting = [o for o in w.bot_orders() if not o["closed"]]
    os.remove(mark(w))
    w.reopen()
    w.until(DAYS[0].close_ts + 1800)
    check("걸어 둔 주문만 남아 있어도 키가 같으면 끝까지 확인함", resting and not w.desk.orders and w.hub._is_on(AID), (resting, w.desk.orders, w.store.run_state(AID)))

    w = bought()                                            # 마지막 주문 뒤에 새 키로 바꾸고, 그 뒤 기록을 잃음
    _my_account(w, "new-id")
    w.until(w.clock.now + 60)
    os.remove(mark(w))
    w.reopen()
    w.until(w.clock.now + 60)
    stop = w.store.run_state(AID).auto_stop
    check("같은 계좌의 키여도 견줄 것이 없으면 짐작하지 않음", stop and stop["code"] == "ACCOUNT_UNKNOWN" and account(w)["level"] == "block", stop)
    _my_account(w)
    check("마지막으로 주문할 때 쓰던 키로 되돌리면 점검이 풀림", account(w)["level"] == "ok", account(w))

    w = Live({"AAA": dip()}, start=False)
    w.store.claim = lambda _owner: (_ for _ in ()).throw(OSError(28, "시험"))
    check("표시를 적지 못하면 켜지 않음", code_of(lambda: w.hub.start_account()) == "SAVE_FAILED" and not w.store.run_state(AID).running, w.store.run_state(AID))

    w = bought()
    os.remove(mark(w))
    w.data.force["AAA"] = 85.0
    w.until(w.clock.now + 60)
    check("이미 확인한 계좌는 도는 동안 파일이 없어져도 손절함", not w.held and w.server.posts, w.held)


def test_new_keys():
    """같은 계좌의 새 키: 한 번만 확인하고 이어서 함. 확인하지 못하는 동안에는 사고팔지 않음"""
    asks = ("GET", "/api/v1/accounts")
    w = bought()
    asked = w.server.calls[asks]
    w.until(w.clock.now + 600)
    check("키가 그대로면 묻지 않음", w.server.calls[asks] == asked)
    _my_account(w, "new-id")
    w.until(w.clock.now + 60)
    check("새 키면 한 번 묻고 이어서 함", w.server.calls[asks] == asked + 1 and w.hub._is_on(AID) and w.hub.snapshot()["protecting"]["on"], w.server.calls[asks])
    w.reopen()
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    check("서버를 다시 켜도 묻지 않고 손절", w.server.calls[asks] == asked + 1 and not w.held, (w.server.calls[asks], w.held))

    w = bought()                                            # 꺼 둔 채 새 키로 바꾼 뒤 화면의 단추
    w.hub.stop_account()
    w.until(w.clock.now + 30)
    _my_account(w, "new-id")
    w.book.memo["locks"]["AAA"] = "MISMATCH"
    w.hub.match_holdings("AAA")
    check("꺼 둔 채로도 같은 계좌면 수량을 맞춤", w.held == w.true() != {} and not w.book.memo["locks"], (w.held, w.book.memo["locks"]))

    w = bought()
    w.server.posts.clear()
    w.server.chaos = lambda m, p: "500" if p.endswith("/accounts") else None
    _my_account(w, "new-id")
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 120)
    guard = w.hub.snapshot()["protecting"]
    check("확인하지 못하면 팔지 않고, 화면과 알림으로 말함", not w.server.posts and w.held and not guard["on"] and "같은 계좌인지" in guard["text"]
          and len(w.said("같은 계좌인지")) == 1 and w.hub._is_on(AID), (guard, w.notes.sent[-3:]))
    w.server.chaos = None
    w.until(w.clock.now + 60)
    check("확인되면 이어서 손절", not w.held and w.hub.snapshot()["protecting"]["on"], w.held)

    w = Live({"AAA": dip()})                                # 매수를 접수했는데 답을 받지 못한 사이에 키가 바뀜
    w.server.halted.add("AAA")
    _never_answers(w, True)
    w.at(7)
    check("접수됐는지 모름", len(w.bot_orders()) == 1 and w.desk.unsure_symbols() == {"AAA"}, w.bot_orders())
    w.server.faults, sent = [], len(w.server.posts)
    _my_account(w, "new-id")
    w.until(w.clock.now + 400)
    check("새 키로 다시 보내지 않고 목록에서 찾아 물음", len(w.server.posts) == sent and [o["state"] for o in w.hub.snapshot()["orders"]] == ["ask"],
          (len(w.server.posts), sent, w.hub.snapshot()["orders"]))

    w = Live({"AAA": dip()})                                # 새 키를 확인한 뒤 서버가 다시 켜짐
    w.server.halted.add("AAA")
    _never_answers(w, True)
    w.at(7)
    w.server.faults, sent = [], len(w.server.posts)
    _my_account(w, "new-id")
    w.once()
    w.reopen()
    w.until(w.clock.now + 400)
    check("서버가 다시 켜져도 새 키로 다시 보내지 않음", len(w.server.posts) == sent and [o["state"] for o in w.hub.snapshot()["orders"]] == ["ask"],
          (len(w.server.posts), sent, w.hub.snapshot()["orders"]))

    w = Live({"AAA": dip(low=99.5)})                        # 매수를 걸어 둔 채 다른 계좌의 키로
    w.server.halted.add("AAA")
    w.at(7)
    resting = [o for o in w.bot_orders() if not o["closed"]]
    w.hub.stop_account()
    cancels = w.server.calls[("POST", "/api/v1/orders/*/cancel")]
    _other_account(w)
    w.until(w.clock.now + 120)
    said = lambda: len(w.said("걸려 있던 주문이 끝났는지 확인하지 못합니다"))  # noqa: E731
    check("걸린 주문의 취소를 다른 계좌로 보내지 않고 알림", resting and w.desk.orders and said() == 1
          and w.server.calls[("POST", "/api/v1/orders/*/cancel")] == cancels, (w.server.calls, w.notes.sent[-3:]))
    w.until(DAYS[0].close_ts + 1800)
    before = said()
    w.until(w.clock.now + 6 * 3600)
    check("밤에는 되풀이해 알리지 않음", said() == before and w.desk.orders, (before, said()))
    _my_account(w)
    w.until(w.clock.now + 120)
    check("원래 키로 되돌리면 취소를 끝냄", not w.desk.orders and all(o["closed"] for o in w.bot_orders()), w.bot_orders())


def test_gap_words():
    """쉰 시간의 말: 직접 끈 것과 서버가 멈춘 것을 구분"""
    w = bought()
    w.hub.stop_account()
    check("끌 때 남은 종목을 이름으로", w.said("손절도 멈췄습니다(예시(AAA))"), w.notes.sent[-1:])
    w.clock.now += 1200
    w.hub.start_account()
    w.until(w.clock.now + 30)
    row = next(e for e in w.hub.events.read(20, AID) if e["type"] == "GAP")
    check("직접 끈 시간은 알리지 않고 기록만", row["level"] == "info" and "꺼져 있던 20분" in row["text"] and not w.said("돌지 못했습니다"), row)
    w = bought()
    w.clock.now += 1200
    w.reopen()
    w.until(w.clock.now + 30)
    check("서버가 멈춰 있었으면 알림", w.said("분 동안 돌지 못했습니다") and w.hub._is_on(AID), w.notes.sent[-2:])


def test_real_market_data():
    """진짜 시세 모듈을 물려도 실거래는 Yahoo 를 부르지 않고, 토스 시세가 없으면 사지 않음"""
    from core.trading.market_data import MarketData
    w = Live({"AAA": dip()}, start=False)
    asked = []

    def yahoo(url, params):
        asked.append(url)
        raise OSError("시험")
    real = MarketData(w.client, yahoo_get=yahoo, cache_dir=tempfile.mkdtemp(dir=TEMP), now=w.clock)
    w.hub = LiveHub(w.store, w.client, real, w.notes, now=w.clock, sleep=w.sleep)
    w.desk = w.hub.desk
    w.clock.now = w.days[0].open_ts - 60
    check("장 운영을 토스에서 못 받으면 켤 수 없음", code_of(w.hub.start_account) == "PREFLIGHT_BLOCKED")
    w.store.claim(w.store.owner(w.client)[1])               # 켤 때 하는 일을 점검만 빼고 그대로
    w.store.start(AID)
    w.at(12)
    check("오류 없이 돌고, 사지 않음", w.hub._is_on(AID) and not w.server.posts, w.store.run_state(AID))
    check("Yahoo 를 부르지 않음", not asked and any("candles" in path for _m, path in w.server.calls), asked[:3])


def test_split():
    """액면분할: 계좌 수량까지 확인한 뒤 고침. 모르면 잠그고 가짜 손절을 하지 않음"""
    day = [(DAYS[0], dip(then={8: 99.6})), (DAYS[1], [9.96] * 390)]
    for known in (True, False):
        w = Live({"AAA": day}, guards__flatten__on=False)
        w.at(395)
        qty = int(w.held["AAA"])
        w.data.ratios[("AAA", DATES[1])] = 0.1 if known else None
        w.server.halted.add("AAA")
        if known:
            w.server.stock["bot"]["AAA"] *= 10
            w.server.bought["AAA"] *= 10
        w.until(DAYS[1].open_ts + 120)
        if known:
            check("수량 10배, 가격 1/10", w.held == {"AAA": qty * 10} and abs(w.book.state.positions["AAA"].entry_price - 9.97) < 0.05, w.held)
            check("팔지 않음, 잠기지 않음", not any(o["orderType"] == "MARKET" for o in w.bot_orders("SELL")) and not w.hub.snapshot()["locks"])
        else:
            check("잠긴 동안 가격 차이를 손실로 보지 않음", w.hub._is_on(AID) and abs(w.hub._day_pnl(w.book.state)[1]) < 1, w.hub._day_pnl(w.book.state))
            check("모르면 잠그고 알림, 팔지 않음", w.held == {"AAA": qty} and "분할" in w.hub.snapshot()["locks"].get("AAA", "") and w.said("분할"))
            w.data.ratios[("AAA", DATES[1])] = 0.1
            w.until(w.clock.now + 400)
            check("비는 나왔는데 계좌 수량이 그대로면 계속 잠금", w.held == {"AAA": qty} and "AAA" in w.hub.snapshot()["locks"])
            w.server.stock["bot"]["AAA"] *= 10
            w.server.bought["AAA"] *= 10
            w.until(w.clock.now + 400)
            check("계좌 수량이 바뀌면 고치고 풀림", w.held == {"AAA": qty * 10} and "AAA" not in w.hub.snapshot()["locks"], w.held)


def test_close_of_day():
    """장 끝: 10분 전부터 매수 취소, 끝나면 정리, 다음 날 이어 감"""
    w = Live({"AAA": [(DAYS[0], dip(370, 99.8)), (DAYS[1], [99.8] * 390)]}, guards__flatten__on=False)
    w.at(379)
    check("끝나기 전에는 매수가 걸려 있음", len(w.server.open("bot", side="BUY")) == 1)
    w.at(381)
    check("10분 전에 취소", not w.server.open("bot") and not w.desk.orders)
    posts = len(w.server.posts)
    w.at(396)
    check("그 뒤 새 매수 없음, 하루 요약", len(w.server.posts) == posts and w.said("하루 손익"))
    check("장이 닫히면 쉼", not w.hub.run_once()["busy"])
    w = bought(guards__flatten__on=True)
    w.at(395)
    check("장 마감 전 정리", not w.held and w.book.state.last_exit["AAA"].reason_code == "FLATTEN", w.held)


def test_left_after_close():
    """정규장이 끝난 뒤에 남은 주문: 미국은 애프터마켓까지 살아 있으므로 끝날 때까지 취소"""
    def resting(**raw):
        w = bought(**raw)
        w.server.halted.add("AAA")                          # 팔려고 냈지만 체결되지 않고 걸려 있음
        w.data.force["AAA"] = 90.0
        w.until(w.clock.now + 30)
        assert w.server.open("bot", side="SELL")
        w.clock.now = DAYS[0].close_ts - 60
        w.once()
        return w
    w = resting()
    w.until(DAYS[0].close_ts + 60)
    check("장이 끝나면 바로 취소", not w.server.open("bot") and w.held and w.said("다 팔리지 않았습니다"), w.server.open("bot"))
    w = resting()
    back = DAYS[0].close_ts + 1200
    w.server.chaos = lambda m, p: "500" if p.endswith("/cancel") and w.clock.now < back else None
    w.until(back + 60)
    check("취소가 20분 동안 안 돼도 되는 대로 취소", not w.server.open("bot") and not w.desk.orders and w.said("취소를 아직 확인하지 못했습니다"), w.server.open("bot"))
    w = resting()
    w.clock.now = DAYS[0].close_ts + 1200                   # 꺼져 있다가 장이 끝난 뒤에 다시 뜸
    w.server.faults = [("POST", "/cancel", "500", 3)]
    w.reopen()
    w.until(w.clock.now + 120)
    check("장이 끝난 뒤 다시 떠도 취소", not w.server.open("bot") and not w.desk.orders, w.server.open("bot"))
    w.until(DAYS[1].open_ts + 30)
    check("그대로 다음 날로", w.held == w.true() != {} and w.hub._is_on(AID))

    days = [market_day(d, "KR") for d in DATES]
    w = Live({"000001": dip(low=69_600, base=70_000, then={8: 69_700})}, market="KR", days=days, real_limits__budget_total=10_000_000,
             real_limits__max_order_amount=5_000_000, guards__flatten__on=False)
    w.at(12)
    assert w.held
    w.clock.now = days[0].trade_end_ts - 20
    w.once()
    before = w.hub.snapshot()["protecting"]
    w.until(days[0].trade_end_ts + 20)
    guard = w.hub.snapshot()["protecting"]
    check("국내 마지막 10분에는 손절을 본다고 하지 않음", "보고 있습니다" in before["text"] and guard["on"] and "지금은 보지 않습니다" in guard["text"], (before, guard))


def test_closed_partial():
    """일부만 체결된 채 장이 끝난 주문: 끝난 줄 알고 산 만큼을 다음 날 지킴"""
    first, second = dip(minute=370, low=99.5), [99.4] * 20 + [90.0] * 370
    w = Live({"AAA": [(DAYS[0], first), (DAYS[1], second)]}, guards__flatten__on=False)
    w.server.close_partial = True
    w.server.portion = lambda o, left: 0 if o["side"] == "BUY" and o["filled"] else 3 if o["side"] == "BUY" else left
    w.server.faults = [("POST", "/cancel", "500", 10_000)]  # 장이 끝날 때까지 취소가 되지 않음
    w.until(DAYS[0].close_ts + w.server.after + 600)
    order = w.bot_orders("BUY")
    check("토스에는 일부 체결로 끝나 있음", len(order) == 1 and order[0]["status"] == "PARTIAL_FILLED" and order[0]["closed"] and w.held == {"AAA": 3}, order)
    check("끝난 주문을 들고 있지 않음", not w.desk.orders, w.hub.snapshot()["orders"])
    w.server.faults = []
    w.until(DAYS[1].open_ts + 30 * 60)
    check("다음 날 손절함", not w.held and not w.true() and not w.server.bad, (w.held, w.server.bad))


def test_quiet_night():
    """장이 닫힌 동안에는 토스 계좌를 묻지 않고, 토스가 점검 중이어도 알리지 않음. 장이 열리면 이어 감"""
    w = Live({"AAA": [(DAYS[0], dip(minute=300)), (DAYS[1], dip())]})
    w.until(DAYS[0].close_ts + 1200)
    said, asked = len(w.notes.sent), sum(w.server.calls.values())
    w.server.chaos = lambda method, path: "500"
    while w.clock.now < DAYS[1].open_ts - 900:
        w.once(120)
    check("묻지도 알리지도 않음", len(w.notes.sent) == said and sum(w.server.calls.values()) == asked, w.notes.sent[said:])
    w.until(DAYS[1].open_ts + 60)
    check("장이 열렸는데 확인하지 못하면 알림", w.said("확인하지 못하고"), w.notes.sent[said:])
    w.server.chaos = None
    w.until(DAYS[1].open_ts + 12 * 60)
    check("되면 이어서 삼", w.bot_orders("BUY")[-1]["ts"] > DAYS[1].open_ts, w.hub._why)


def test_buttons_mid_cycle():
    """토스에 묻는 사이에 끄기·멈춤을 누름: 그 뒤로는 돌던 바퀴도 주문을 내지 않고, 오류로 멈추지도 않음"""
    def press(part, act, w):
        answer, seen = w.server.answer, []

        def spy(method, path, params, body):
            if part in path and method != "POST" and not seen:
                act()
                seen.append(len(w.server.posts))
            return answer(method, path, params, body)
        w.server.answer = spy
        return seen

    for part in ("/sellable-quantity", "/holdings", "/api/v1/orders"):
        w = bought(methods__vwap_reversion__params__m_pct=3.0)
        w.data.force["AAA"] = 90.0
        LOGS.clear()
        seen = press(part, w.hub.stop_account, w)
        w.until(w.clock.now + 90)
        check(f"{part}: 끈 뒤에는 주문이 없음", seen and len(w.server.posts) == seen[0], w.server.posts[-1:])
        check(f"{part}: 오류 없음", not [m for m in LOGS if "오류" in m] and w.store.run_state(AID).auto_stop is None, LOGS[-3:])
    w = bought(methods__vwap_reversion__params__m_pct=3.0, limits__daily_loss_pct=1)
    ask, before, w.data.force["AAA"] = w.data.last_prices, len(w.server.posts), 90.0
    asked = []

    def cut(*args):                                         # 떨어진 가격을 두 번째로 받는 바로 그때 끔
        asked.append(1)
        if len(asked) == 2:
            w.hub.stop_account()
        return ask(*args)
    w.data.last_prices = cut
    w.until(w.clock.now + 90)
    check("껐으면 하루 손실로도 팔지 않음", len(asked) == 2 and len(w.server.posts) == before and w.store.run_state(AID).auto_stop is None
          and not w.hub._closing and w.held == w.true() != {}, (asked, w.server.posts[-1:], w.store.run_state(AID)))
    w = Live({"AAA": dip(then={8: 99.6})})
    w.at(4)
    seen = press("/buying-power", lambda: w.hub.pause_buy(AID, True), w)
    w.at(15)
    check("멈춘 뒤에는 사지 않음", seen and not w.server.posts and not w.held, w.server.posts)


def test_rejected_after_accept():
    """접수된 뒤에 거부되는 손절: 끝없이 되풀이하지 않고 알리며, 풀리면 팖. 거절되는 매수는 세 번 뒤 쉼"""
    w = bought(methods__vwap_reversion__params__m_pct=3.0)
    w.server.late_reject.add("AAA")
    before = len(w.server.posts)
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 600)
    tried = len(w.server.posts) - before
    check("1분에 한 번으로 줄임", 5 <= tried <= 14, tried)
    check("거부와 팔리지 않음을 알림", w.said("예시(AAA) 매도 주문을 토스가") and w.said("예시(AAA): 팔아야 하는데 팔리지 않습니다"), w.notes.sent[-3:])
    w.server.late_reject.clear()
    w.until(w.clock.now + 90)
    check("풀리면 팖", not w.held and not w.true() and not w.server.bad)

    w = Live({"AAA": dip(count=390)}, limits__orders_per_hour=60)
    w.server.refuse["AAA"] = "stock-restricted"
    w.at(28)
    tried = len(w.server.posts)
    check("세 번 거절되면 더 내지 않음", tried == 3 and "쉽니다" in w.hub._why.get("AAA", ""), (tried, w.hub._why))
    w.server.refuse.clear()
    w.at(50)
    check("30분 뒤에 다시 해 봄", len(w.server.posts) > tried and not w.server.bad)


def test_stale_exit():
    """팔기로 정했지만 팔지 못한 채 한참 꺼져 있었음: 지금 가격으로 다시 판단함"""
    def stuck():
        w = bought(methods__vwap_reversion__params__m_pct=3.0)
        w.data.force["AAA"] = 90.0
        w.server.chaos = lambda method, path: "429" if method == "POST" else None
        w.until(w.clock.now + 20)
        assert w.book.memo["exits"], w.book.memo
        w.server.chaos, w.data.force["AAA"] = None, 99.7
        return w
    w = stuck()
    w.clock.now += 3600
    w.reopen()
    w.until(w.clock.now + 400)
    check("서버가 한 시간 꺼졌다 켜지면 옛 손절을 하지 않음", w.held and not [o for o in w.bot_orders("SELL") if o["orderType"] == "MARKET"], w.held)
    w = stuck()
    w.hub._auto_stop(AID, "CRASH", "시험")
    w.until(w.clock.now + 30)
    w.hub.start_account(AID, acknowledge=True)
    w.until(w.clock.now + 60)
    check("자동으로 멈춘 것을 다시 켰을 때도", w.held and not [o for o in w.bot_orders("SELL") if o["orderType"] == "MARKET"], w.held)
    w.data.force["AAA"] = 90.0
    w.until(w.clock.now + 60)
    check("지금도 손절할 가격이면 팖", not w.held and not w.true())


def test_quick_cycles():
    """단추를 눌러 바퀴가 이어 돌아도, 튄 가격 하나를 두 번 센 것으로 치지 않음"""
    w = bought(methods__vwap_reversion__params__m_pct=3.0)
    w.data.force["AAA"] = 90.0
    for _ in range(4):
        w.once(0.5)
    check("2초 사이에는 팔지 않음", w.held and not w.bot_orders("SELL"))
    w.once()
    w.once()
    check("간격을 두고 두 번 보면 팖", len(w.bot_orders("SELL")) == 1)


def test_settle():
    """토스가 봇의 주문을 모른다고 함: 그 종목을 잠그고, 사용자가 앱에서 확인한 뒤 끝낼 수 있음"""
    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    gone = w.server.open("bot")[0]
    del w.server.orders[gone["id"]]
    w.until(w.clock.now + 200)
    odd = w.hub.snapshot()["orders"]
    check("확인이 필요한 주문으로 보여 줌", [o["state"] for o in odd] == ["odd"] and w.said("AAA"), odd)
    w.server.chaos = lambda method, path: "500" if path == "/api/v1/orders" else None
    check("토스를 볼 수 없으면 끝내지 않음", code_of(lambda: w.hub.settle(odd[0]["id"])) == "BUSY" and w.desk.orders)
    w.server.chaos = None
    w.server.orders[gone["id"]] = gone
    check("아직 걸려 있으면 끝내지 않음", code_of(lambda: w.hub.settle(odd[0]["id"])) == "INVALID" and w.desk.orders)
    del w.server.orders[gone["id"]]
    w.hub.settle(odd[0]["id"])
    check("없으면 끝냄", not w.desk.orders and code_of(lambda: w.hub.settle(odd[0]["id"])) == "RESOLVED")
    w.reopen()
    check("다시 켜도 끝난 채로", not w.desk.orders and not w.server.bad)
    for value in ([], {}, None, 3, "bt-none"):
        check(f"이상한 번호 {value!r}", code_of(lambda: w.hub.settle(value)) == code_of(lambda: w.hub.resolve(value, True)) == "NOT_FOUND")


def test_stop_and_sell_all():
    """끄기와 모두 팔고 끄기"""
    w = bought()
    info = w.hub.stop_info()
    check("끄기 전에 보여 줄 것", len(info["holdings"]) == 1 and "손절도 멈춥니다" in info["text"])
    w.hub.sell_all_stop()
    check("파는 동안 새로 사기를 다시 시작할 수 없음", code_of(lambda: w.hub.pause_buy(AID, False)) == "BUSY")
    w.until(w.clock.now + 30)
    check("다 팔고 꺼짐", not w.held and not w.store.run_state(AID).running and not w.true())

    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    w.server.fill_on_cancel = True
    w.hub.sell_all_stop()
    w.until(w.clock.now + 60)
    check("뒤늦게 체결된 매수까지 팔고 꺼짐", w.bot_orders("SELL") and not w.true() and not w.store.run_state(AID).running, w.true())

    w = bought()
    w.data.force["AAA"] = 90.0
    w.hub.stop_account()
    w.until(w.clock.now + 60)
    check("끄면 주식은 그대로, 팔지 않음", w.held == w.true() != {} and not w.server.open("bot") and w.said("손절도 멈췄습니다"))
    check("꺼진 계좌의 팔기는 거절", code_of(lambda: w.hub.sell(AID, "AAA")) == "STOPPED")
    w = bought()
    w.hub.sell(AID, "AAA")
    w.until(w.clock.now + 15)
    check("한 종목 팔기", not w.held and w.store.run_state(AID).running and not w.store.run_state(AID).sell_now)

    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    w.server.chaos = lambda m, p: "500" if p.endswith("/cancel") else None
    w.hub.stop_account()
    w.until(w.clock.now + 90)
    check("끈 뒤 취소를 확인하지 못하면 알림", w.said("취소됐는지 아직 확인하지 못했습니다"))
    w.server.chaos = None
    w.until(w.clock.now + 30)
    check("그래도 끝까지 취소함", not w.server.open("bot") and not w.desk.orders)


def test_preflight():
    """시작 점검: 막는 것과 알리는 것"""
    def levels(w):
        return {i["id"]: i["level"] for i in w.hub.preflight()}
    base = lambda **raw: Live({"AAA": dip()}, start=False, **raw)  # noqa: E731
    w = base()
    items = w.hub.preflight()
    check("문제가 없으면 막지 않음", all(i["level"] != "block" for i in items) and all({"id", "label", "level", "text"} == set(i) for i in items), items)
    check("점검은 주문을 만들지 않음", not w.server.posts)
    check("장이 닫혀 있으면 알림만", levels(w)["session"] == "warn")
    w.server.cash = 0
    check("살 돈이 없으면 막음", levels(w)["money"] == "block")
    w.server.cash = 500
    check("예산보다 적으면 알림", levels(w)["money"] == "warn")
    check("손절을 끈 설정은 저장도 할 수 없음", code_of(lambda: base(guards__stop_loss__on=False)) == "INVALID")
    w = base(real_limits__emergency_stop__on=True)
    check("아직 없는 기능(비상 손절)은 막음", levels(w)["emergency"] == "block")
    w = base(limits__position_pct=60)
    check("비중의 합이 100%를 넘으면 알림", levels(w)["config"] == "warn")
    for warning, level in (("LIQUIDATION_TRADING", "block"), ("INVESTMENT_RISK", "warn")):
        w = base()
        w.server.warnings["AAA"] = [warning]
        check(f"매수 유의 {warning}", levels(w)["stocks"] == level)
    w = base()
    w.server.stocks["AAA"] = {"status": "DELISTED"}
    check("상장 폐지는 막음", levels(w)["stocks"] == "block")
    w = base()
    w.server.chaos = lambda m, p: "500" if "warnings" in p else None
    check("종목을 확인하지 못하면 막음", levels(w)["stocks"] == "block")
    w = base()
    w.server.fee_pct = 0.3
    check("수수료가 다르면 알림", levels(w)["commission"] == "warn")
    w = base()
    w.data.day_source = "rule"
    check("장 운영을 확인하지 못하면 막음", levels(w)["session"] == "block")
    w = base()
    w.server.chaos = lambda m, p: "500" if "accounts" in p else None
    check("계좌를 확인하지 못하면 막음", levels(w)["account"] == "block")
    w = base()
    w.server.stock["user"]["AAA"] = 3
    w.server.user_order("AAA", "SELL", 1, 200.0)
    got = levels(w)
    check("직접 가진 종목·직접 낸 주문은 알림", got["holdings"] == "warn" and got["open"] == "warn", got)
    w.server.warnings["AAA"] = ["INVESTMENT_RISK"]
    said = {i["id"]: i["text"] for i in w.hub.preflight()}
    check("점검도 종목을 이름으로 부름", all("예시(AAA)" in said[key] for key in ("holdings", "open", "stocks")), said)
    w = Live({"AAA": dip()})
    w.server.halted.add("AAA")
    _never_answers(w, False)
    w.at(8)
    check("확인하지 못한 주문이 있으면 막음", levels(w)["orders"] == "block")

    def at_once(w, price):
        w.data.force["AAA"] = price
        return next((i["text"] for i in w.hub.preflight() if i["id"] == "sell_now"), None)
    w = bought(limits__daily_loss_pct=2.0)
    w.hub.stop_account()
    w.once()
    check("켜도 팔 것이 없으면 말하지 않음", at_once(w, 99.0) is None)
    check("손절가 아래면 켜기 전에 알림", "예시(AAA)" in (at_once(w, 95.0) or "") and "손절가" in at_once(w, 95.0), at_once(w, 95.0))
    check("손실 한도를 넘었으면 모두 판다고 알림", "모두 팔고" in (at_once(w, 85.0) or ""), at_once(w, 85.0))
    w.data.quiet.add("AAA")
    check("가격을 모르면 모른다고 함", "확인하지 못한" in (at_once(w, 99.0) or ""), at_once(w, 99.0))
    w.data.quiet.clear()
    w.data.force["AAA"] = 85.0
    w.hub.start_account()
    w.until(w.clock.now + 60)
    check("알린 대로 팖", not w.true() and not w.hub._is_on(AID), (w.held, w.store.run_state(AID)))


def test_warning_stock():
    """장중에 매수 유의가 붙은 종목은 사지 않음"""
    w = Live({"AAA": dip()})
    w.server.warnings["AAA"] = ["LIQUIDATION_TRADING"]
    w.at(15)
    check("사지 않음, 까닭을 보여 줌", not w.server.posts and any("유의" in r["reason"] for r in w.hub.snapshot()["decision"]["symbols"]))


def test_breakout():
    """돌파 매수: 기준에 닿을 때까지 주문을 내지 않고, 두 번 확인한 뒤 상한이 있는 지정가로"""
    w = Live({"AAA": dip(low=100.0)}, on=())
    from core.trading.models import PendingOrder
    w.at(3)
    key = "w_1_AAA"
    w.book.state.pending[key] = PendingOrder(key, "AAA", "BUY", "breakout", None, "price", 101.0, 5, 0.0, int(w.clock.now), "swing_repeat",
                                            "ENTRY", "시험", 0.5, 520.0, 3.0, None)
    w.hub._judge = lambda *a: None
    w.until(w.clock.now + 20)
    check("닿기 전에는 주문이 없음", not w.server.posts and key in w.book.state.pending)
    w.data.force["AAA"] = 101.2
    w.once()
    check("한 번으로는 사지 않음", not w.server.posts)
    w.data.force["AAA"] = 100.0
    w.until(w.clock.now + 15)
    check("튄 가격이면 그대로 기다림", not w.server.posts)
    w.data.force["AAA"] = 101.2
    w.until(w.clock.now + 15)
    body = w.server.posts[0][1]
    check("상한 지정가로 삼", body["orderType"] == "LIMIT" and float(body["price"]) == 101.5 and body["quantity"] == "5", body)
    check("샀음", w.held == w.true() == {"AAA": 5}, (w.held, w.true()))


def test_last_gate():
    """마지막 문지기: 엔진이 무엇을 정하든 자리·총액·1회 최대·현금·매수 가능액 안에서만"""
    from core.trading.live_runner import _Now
    from core.trading.models import Intent
    names = ("AAA", "BBB", "CCC", "DDD")

    def tries(faults=(), cash=1e6, **raw):
        w = Live({s: dip(low=100.0) for s in names}, on=(), **raw)
        w.at(3)
        w.server.cash, w.server.faults = cash, list(faults)
        w.server.halted.update(names)
        cfg = w.store.get_config(AID)
        c = _Now(w.clock.now, cfg, None, w.store.run_state(AID), replace(w.days[0], source="toss"))
        c.flags = w.hub._flags_now(c, w.book)
        for s in names:
            it = Intent("place", s, "BUY", "limit", 90, 100.0, "price", 0.0, "vwap_reversion", "ENTRY", "", None, 0.0, 9_100.0, 3.0, None)
            w.hub._buy(c, w.book, it, 100.0, 1)
        return w, [(o["symbol"], o["quantity"]) for o in w.bot_orders()]
    w, got = tries(limits__max_positions=2, real_limits__max_order_amount=2_000)
    check("자리와 1회 최대", got == [("AAA", 19), ("BBB", 19)] and "자리" in w.hub._why["CCC"], (got, w.hub._why))
    w, got = tries(limits__max_positions=4, real_limits__max_order_amount=6_000)
    check("총액: 남은 만큼만", [q for _s, q in got] == [59, 40], got)
    w, got = tries([("POST", "/api/v1/orders", "lost", 9)], limits__max_positions=4, real_limits__max_order_amount=6_000)
    check("접수됐는지 모르는 주문도 산 것으로 셈", [q for _s, q in got] == [59, 40], got)
    w, got = tries(cash=1_050, limits__max_positions=4)
    check("토스의 매수 가능액까지만", [q for _s, q in got] == [10], got)
    w.once()
    c = _Now(w.clock.now, w.store.get_config(AID), None, None, w.days[0])
    check("끝나지 않은 주문이 있는 종목에는 더 내지 않음", w.desk.of("AAA") and "걸려" in w.hub._cannot_buy(c, w.book, "AAA", 2))


def test_korea():
    """국내: 정수 가격과 호가 단위, 세금, 장 끝 단일가 앞에서 매수 취소"""
    days = [market_day(d, "KR") for d in DATES]
    w = Live({"000001": dip(low=69_600, base=70_000, then={8: 69_700, 20: 70_900})}, market="KR", days=days, real_limits__budget_total=10_000_000,
             real_limits__max_order_amount=5_000_000)
    w.server.tick = 100
    w.at(30)
    check("사고 팔았고 장부와 서버가 같음", w.held == w.true() == {} and len(w.bot_orders("SELL")) == 1, (w.held, w.true(), w.hub._why))
    bodies = [b for _t, b in w.server.posts]
    check("가격은 호가 단위의 정수 글자", bodies and all(re.fullmatch(r"\d+", b.get("price", "0")) for b in bodies) and not w.server.bad, bodies)
    w = Live({"000001": dip(low=69_900, base=70_000)}, market="KR", days=days, real_limits__budget_total=10_000_000,
             real_limits__max_order_amount=5_000_000, guards__flatten__on=False)
    w.server.tick = 100
    w.until(days[0].trade_end_ts - 30)
    check("단일가 앞까지는 매수가 걸려 있음", len(w.server.open("bot")) == 1)
    w.until(days[0].trade_end_ts + 30)
    check("단일가가 시작되면 취소", not w.server.open("bot") and not w.desk.orders)


def test_legacy_api():
    """서버 시작 때 옛 봇의 켜짐 표시를 끌 때도 자리표를 거침"""
    import test_vwap_reliability  # noqa: F401  설정 파일과 알림을 임시 자리로 돌려 둡니다
    from core.vwap import config_manager as cm
    from core.trading import status
    kept = (cm.load_dotenv, live_lease.FOLDER, status._hub)
    cm.load_dotenv = lambda *a, **k: False
    try:
        from api import vwap_api
        w = Live({"AAA": dip()}, start=False)
        live_lease.FOLDER = os.path.join(w.root, AID)
        status._hub = paper.PaperHub(paper.AccountStore(w.root, now=w.clock), w.data, w.notes, now=w.clock)
        old = {**cm.VwapConfigManager.get_default_config(), "real_ticker": "AAA", "real_is_running": True}

        def restart():
            live_lease._conflict = False
            cm.VwapConfigManager.save_config({**old})
            vwap_api.retire_old_bots()
            return cm.VwapConfigManager.load_config()
        config = restart()
        check("옛 봇은 끄고 옮겼다는 기록을 남김", not config["real_is_running"]
              and config["real_auto_stop"]["reason_code"] == "MOVED", config["real_auto_stop"])
        w.hub.start_thread = lambda: None
        old["real_is_running"] = False
        cm.VwapConfigManager.save_config({**old})
        w.hub.start_account()
        old["real_is_running"] = True
        config = restart()
        check("둘 다 켜짐이면 옛 봇의 켜짐을 끄고, 새 쪽도 이어서 켜지 않게 함", not config["real_is_running"]
              and config["real_auto_stop"]["reason_code"] == "MOVED" and live_lease._conflict)
    finally:
        cm.load_dotenv, live_lease.FOLDER, status._hub = kept
        live_lease._starting.clear()
        live_lease._conflict = False
        live_lease._alive.clear()


def test_budget_change():
    """총액을 바꾸면 장부의 돈도 맞춰지고 손익으로 보이지 않음"""
    w = bought()
    before = w.hub._day_pnl(w.book.state)[0]
    for total in (15_000, 3_000):
        w.raw["real_limits"]["budget_total"] = total
        w.save(w.raw)
        w.once()
        check(f"총액 {total}", abs(w.book.ledger.invested - total) < 0.02 and abs(w.hub._day_pnl(w.book.state)[0] - before) < 25, w.book.ledger.invested)
    w.raw["real_limits"]["budget_total"] = 1_500
    w.save(w.raw)
    w.once()
    check("가진 주식보다 작게 줄이면 남은 현금까지만", w.book.state.cash >= 0 and w.book.ledger.invested > 1_500)


def test_high_value():
    """1억 원 이상 주문을 내지 않고, 그 확인 값을 보내는 코드도 없음"""
    folder = os.path.join(paper.os.path.dirname(live_orders.__file__))
    text = "".join(open(os.path.join(folder, n), encoding="utf-8").read() for n in os.listdir(folder) if n.endswith(".py"))
    check("확인 값을 다루는 코드가 없음", "confirmHighValueOrder" not in text and "confirm_high" not in text)
    w = Live({"AAA": dip()}, start=False)
    order = live_orders.LiveOrder("bt-1", "AAA", "BUY", "limit", 1_000.0, 100.0, 0, DATES[0], "m", "ENTRY", "")
    try:
        w.desk.submit(order)
        stopped = False
    except ValueError:
        stopped = True
    check("상한을 넘는 주문은 적지도 보내지도 않음", stopped and not w.server.posts)
    w.raw["real_limits"].update(budget_total=10_000_000, max_order_amount=200_000)
    check("1회 최대를 코드의 상한보다 크게 저장할 수 없음", code_of(lambda: w.save(w.raw)) == "INVALID")


def test_big_sells():
    """값이 크게 오른 종목: 토스가 확인 값을 요구하는 금액이 되지 않게 나눠 팔고, 봇이 멈추지 않음"""
    days = [market_day(d, "KR") for d in DATES]
    w = Live({"000001": dip(low=69_600, base=70_000, then={8: 69_700})}, market="KR", days=days, real_limits__budget_total=400_000_000,
             real_limits__max_order_amount=50_000_000, limits__position_pct=100, limits__cash_reserve_pct=0,
             methods__vwap_reversion__params__m_pct=5.0)
    w.server.tick, w.server.cash = 100, 1e12
    w.at(12)
    assert w.held, w.hub._why
    qty, w.data.force["000001"] = int(w.held["000001"]), 160_000
    check("평가액이 1억 원을 넘음", qty * 160_000 > 100_000_000, qty)
    w.hub.sell(AID, "000001")
    w.until(w.clock.now + 60)
    sells = w.bot_orders("SELL")
    check("5천만 원 안에서 나눠 모두 팖", len(sells) >= 3 and all(o["quantity"] * 160_000 <= 50_000_000 for o in sells)
          and not w.held and not w.true() and not w.said("팔리지 않습니다"), (w.held, sells))
    check("계속 켜져 있음", w.store.run_state(AID).running and not w.server.bad, w.server.bad)

    w = Live({"AAA": dip(then={8: 99.6, 9: 100.4})}, real_limits__budget_total=200_000, real_limits__max_order_amount=30_000,
             limits__position_pct=100, methods__vwap_reversion__params__m_pct=3.0, limits__cash_reserve_pct=0)
    w.at(30)
    order = w.server.open("bot", side="SELL")
    check("산 금액보다 비싼 익절 주문도 냄", len(order) == 1 and order[0]["quantity"] * order[0]["price"] > 30_000, order)
    check("매수 상한 때문에 멈추지 않음", w.store.run_state(AID).running, w.store.run_state(AID))
    piece = live_orders.sell_piece
    check("한 번에 팔 수량", [piece("KR", "limit", 1000, 160_000), piece("KR", "market", 1000, 160_000), piece("US", "market", 3, 700_000),
                        piece("US", "limit", 10, None), piece("US", "market", 0.4, 100)] == [562, 312, 1, 10, 0])


def test_lease():
    """옛 봇과 새 실거래는 함께 켜지지 않음"""
    from core.vwap import config_manager
    kept = (config_manager.CONFIG_PATH, live_lease.FOLDER, dict(live_lease._alive))
    legacy = os.path.join(tempfile.mkdtemp(dir=TEMP), "vwap_config.json")

    def old(**values):
        with open(legacy, "w", encoding="utf-8") as f:
            json.dump({"real_ticker": "AAA", **values}, f)
    config_manager.CONFIG_PATH = legacy
    try:
        old(real_is_running=True)
        w = Live({"AAA": dip()}, start=False)
        live_lease.FOLDER = os.path.join(w.root, AID)
        check("옛 봇이 켜져 있으면 새 실거래를 켤 수 없음", code_of(w.hub.start_account) == "PREFLIGHT_BLOCKED" and not w.store.run_state(AID).running)
        old(real_is_running=False)
        w.hub.start_account()
        ok, why = live_lease.acquire("legacy")
        check("새 실거래가 켜져 있으면 옛 봇을 켤 수 없음", not ok and "먼저 꺼" in why, why)
        w.hub.stop_account()
        w.once()
        check("끄면 켤 수 있음", live_lease.acquire("legacy")[0])
        check("옛 봇이 켜지는 중이면 새 실거래는 거절", not live_lease.acquire("new")[0])
        live_lease.finish("legacy", False)
        w.hub.start_account()
        old(real_is_running=True)
        live_lease._alive.clear()
        w.open_up()
        w.hub.start_thread = lambda: None
        first = live_lease.acquire("legacy", restoring=True)
        w.hub.restore()
        run = w.store.run_state(AID)
        check("둘 다 켜짐으로 저장돼 있으면 둘 다 켜지 않음", not first[0] and not run.running and run.auto_stop["code"] == "LEGACY_RUNNING")
        with open(legacy, "w", encoding="utf-8") as f:
            f.write("{깨짐")
        live_lease._conflict = False
        check("옛 설정을 읽을 수 없으면 거절", not live_lease.acquire("new")[0])
        old(real_is_running=True, real_auto_stop={"text": "멈춤"})
        got = []

        def both(kind):
            got.append((kind, live_lease.acquire(kind)[0]))
        threads = [threading.Thread(target=both, args=(k,)) for k in ("legacy", "new") * 4]
        [t.start() for t in threads]
        [t.join() for t in threads]
        check("동시에 눌러도 한쪽만", len({k for k, ok in got if ok}) == 1, got)
    finally:
        live_lease._starting.clear()
        live_lease._conflict = False
        config_manager.CONFIG_PATH, live_lease.FOLDER = kept[:2]
        live_lease._alive.clear()
        live_lease._alive.update(kept[2])


def test_other_process():
    """다른 프로세스가 실거래를 돌리는 중에 하나가 더 뜸: 그쪽의 주문과 파일을 건드리지 않음"""
    w = Live({"AAA": dip(low=99.8)})
    w.at(8)
    first = w.hub
    check("첫 번째가 주문을 걸어 둠", len(w.server.open("bot")) == 1)
    folder = os.path.join(w.root, AID)
    files = {n: open(os.path.join(folder, n), "rb").read() for n in os.listdir(folder)}
    real, threads = live_lease.acquire, []
    live_lease.acquire = lambda kind, restoring=False: (False, live_lease.OTHER_PROCESS)
    try:
        w.open_up()
        w.hub.start_thread = lambda: threads.append(1)
        w.hub.restore()
    finally:
        live_lease.acquire = real
    for _ in range(5):
        w.once()
    check("돌지 않고 알림", not threads and not w.hub._is_on(AID) and w.said("다른 곳에서") and "다른 곳에서" in w.hub.snapshot()["reason"], w.notes.sent[-1:])
    order = next(iter(first.desk.orders))
    for name, act in {"켜기": lambda: w.hub.start_account(AID, True), "끄기": w.hub.stop_account, "멈춤": lambda: w.hub.pause_buy(AID, True),
                      "팔기": lambda: w.hub.sell(AID, "AAA"), "모두 팔기": w.hub.sell_all_stop, "대답": lambda: w.hub.resolve(order, True),
                      "정리": lambda: w.hub.settle(order), "맞추기": lambda: w.hub.match_holdings("AAA")}.items():
        code = code_of(act)
        check(f"{name}도 거절", code == "LEGACY_RUNNING" or (name == "팔기" and code == "NOT_FOUND"), code)
    check("주문을 취소하지 않음", len(w.server.open("bot")) == 1 and not [c for c in w.server.calls if "/cancel" in c[1]], w.server.calls)
    check("파일을 바꾸지 않음", files == {n: open(os.path.join(folder, n), "rb").read() for n in os.listdir(folder)})
    first.run_once()
    check("첫 번째는 이어서 돎", first._is_on(AID) and first.desk.orders and not w.server.bad)


def test_legacy_import():
    """옛 설정 옮기기: 꺼짐, 기법 꺼짐, 빈 금액, 알림"""
    old = {"real_ticker": "aaa", "real_market": "US", "real_interval": "5m", "real_n_percent": 1.2, "real_m_percent": 0.8, "real_x_percent": 3.0,
           "real_k_percent": 25.0, "real_initial_balance": 1000, "real_max_daily_loss_limit": 2.0, "real_start_time": "23:45",
           "real_use_adx_filter": True, "real_adx_period": 14, "real_adx_threshold": 30.0, "real_use_rsi_filter": False,
           "real_use_vwap_band": False, "real_vwap_band_sigma": 2.0, "real_is_running": True}
    raw, notes = legacy_import.build_real_config(old, "2026-01-05")
    check("기법 꺼짐, 금액 비어 있음", not any(m["on"] for m in raw["methods"].values()) and raw["real_limits"]["budget_total"] == 0
          and raw["real_limits"]["max_order_amount"] == 0)
    method, limits = raw["methods"]["vwap_reversion"]["params"], raw["limits"]
    check("값을 옮김", (method["n_pct"], method["m_pct"], raw["bar"], raw["symbols"][0]["symbol"]) == (1.2, 0.8, "5m", "AAA")
          and (limits["position_pct"], limits["daily_loss_pct"], limits["max_positions"]) == (25, 2, 1)
          and raw["guards"]["stop_loss"]["params"]["pct"] == 3 and raw["filters"]["adx"]["params"]["reversal_max"] == 30)
    check("시작 시각은 장 시작 뒤 쉬는 시간으로", raw["filters"]["session_edges"]["params"]["first_min"] == 15)
    check("금액을 직접 정해야 한다고 알림", any("총액" in n for n in notes) and any("새로 생긴 보호" in n for n in notes))
    filled = {**raw, "real_limits": {**raw["real_limits"], "budget_total": 1000, "max_order_amount": 500}, "id": "real", "created_at": 1}
    check("금액만 넣으면 검사를 통과", not validate_config(filled)[1], validate_config(filled)[1])
    store = RealStore(tempfile.mkdtemp(dir=TEMP), now=Clock(DAYS[0].open_ts))
    check("저장하면 꺼진 계좌", not store.create("US", raw).running and store.raw_config(AID)["symbols"][0]["symbol"] == "AAA")
    small, why = legacy_import.build_real_config({**old, "real_n_percent": 0.01}, "2026-01-05")
    check("N이 너무 작으면 옮기지 않고 까닭을 알림", small is None and "0.05%" in why[0])
    odd, notes = legacy_import.build_real_config({**old, "real_x_percent": 90, "real_k_percent": "없음", "real_ticker": "!!"}, "2026-01-05")
    check("범위를 벗어난 값은 고치고 알림", odd["guards"]["stop_loss"]["params"]["pct"] == 20 and odd["symbols"] == [] and len(notes) >= 7, notes)


def test_threads():
    """스레드: 켜면 돌고, 죽으면 멈춤으로 저장. 토스에 묻는 동안 계좌를 잠그지 않음"""
    w = Live({"AAA": dip()}, start=False)
    held = []
    answer = w.server.answer

    def spy(*args):
        def look():
            free = w.store.lock(AID).acquire(timeout=0.2)
            held.append(not free)
            if free:
                w.store.lock(AID).release()
        t = threading.Thread(target=look)
        t.start()
        t.join()
        return answer(*args)
    w.server.answer = spy
    w.hub.start_account()
    w.at(12)
    check("토스에 묻는 동안 화면이 막히지 않음", held and not any(held), Counter(held))
    w.server.answer = answer
    w.hub.enable_thread()
    check("스레드가 돎", w.hub.thread_alive())
    w.hub.stop_thread()
    check("멈추면 끝남", not w.hub.thread_alive())

    def boom():
        raise RuntimeError("시험")
    w.hub.run_once = boom
    w.hub.start_thread()
    paper.time.sleep(0.3)
    run = w.store.run_state(AID)
    check("스레드가 죽으면 자동 정지로 저장", not run.running and run.auto_stop["code"] == "CRASH" and w.said("실행기가 오류로"))

    w = bought()
    w.hub._watch = lambda *a: 1 / 0
    w.until(w.clock.now + 20)
    run = w.store.run_state(AID)
    check("처리 중 오류도 자동 정지, 팔지 않음", run.auto_stop["code"] == "CRASH" and not w.server.open("bot") and w.held == w.true())


def test_stop_while_starting():
    """켜기 전 점검이 도는 몇 초 사이에 끄기를 누르면 켜지 않음"""
    w = Live({"AAA": dip()}, start=False)
    real = w.hub.preflight

    def slow():
        items = real()
        w.hub.stop_account()
        return items
    w.hub.preflight = slow
    check("끄기가 이김", code_of(w.hub.start_account) == "STOPPED" and not w.hub._is_on(AID) and not w.store.run_state(AID).running)
    check("자리도 돌려줌", live_lease.check("legacy")[0] and not live_lease._starting)
    w.hub.preflight = real
    w.hub.start_account()
    check("다시 켜면 켜짐", w.hub._is_on(AID))


def test_viewed_while_starting():
    """켜는 사이에 화면이 읽어도 '스레드가 죽었다'고 보고 멈추지 않음"""
    w = Live({"AAA": dip()}, start=False)
    w.hub.run_once = lambda: {"busy": False}
    w.hub._auto_thread = True                               # 서버가 뜬 뒤, 실거래를 아직 켠 적이 없음
    prepare, viewer = w.hub._prepare_start, threading.Thread(target=w.hub.check_thread)

    def viewed(*args):                                      # 읽는 쪽은 저장이 끝나 자물쇠가 풀리는 순간을 기다립니다
        viewer.start()
        paper.time.sleep(0.1)
        return prepare(*args)
    w.hub._prepare_start = viewed
    w.hub.start_account()
    viewer.join(5)
    run = w.store.run_state(AID)
    check("켜짐을 저장하는 사이에 읽음", run.running and not run.auto_stop and w.hub.thread_alive() and not w.said("실행기가 오류로"), run.auto_stop)
    w.hub.stop_thread()

    class Viewed(threading.Thread):                         # 서버가 뜰 때: 스레드를 켜는 사이에 읽음
        def start(self):
            w.hub.check_thread()
            super().start()
    real = paper.threading.Thread
    paper.threading.Thread = Viewed
    try:
        w.hub.restore()
    finally:
        paper.threading.Thread = real
    run = w.store.run_state(AID)
    check("서버가 뜨는 사이에 읽음", run.running and not run.auto_stop and w.hub.thread_alive(), run.auto_stop)
    w.hub.stop_thread()


def test_status():
    """서버 연결: 홈 요약, 다시 켜기"""
    from core.trading import status
    from core.trading.accounts import AccountStore
    kept = status._hub, status._live
    w = Live({"AAA": dip()})
    try:
        status._hub = paper.PaperHub(AccountStore(w.root, now=w.clock), w.data, w.notes, now=w.clock)
        check("가상 계좌 목록에는 실제 계좌가 없음", not status._hub.overview())
        status._live = w.hub
        w.hub._auto_thread = False
        items = status.home_items()
        check("홈에 실거래 한 줄", len(items) == 1 and items[0]["name"].startswith("실거래") and set(items[0]) == {"name", "running", "auto_stopped", "reason"})
        w.hub.run_once = lambda: {"busy": False}
        status.start_all()
        check("켜져 있던 실거래를 이어서 돌림", w.hub.thread_alive() and status.home_items()[0]["running"])
        w.hub.stop_thread()
    finally:
        from core.trading.toss_client import get_toss_client
        get_toss_client().on_conflict = None
        status._hub, status._live = kept


def test_secrets():
    """로그와 알림에 토큰·키·계좌 번호·응답 본문이 없음"""
    w = bought()
    w.server.chaos = lambda m, p: random.Random(w.clock.now).choice(["500", "lost", "401", None])
    w.until(w.clock.now + 120)
    said = "\n".join([*LOGS, *(m for _k, m in w.notes.sent), json.dumps(w.hub.snapshot(), ensure_ascii=False)])
    files = "".join(open(os.path.join(w.root, d, f), encoding="utf-8").read() for d in ("", AID) for f in os.listdir(os.path.join(w.root, d))
                    if os.path.isfile(os.path.join(w.root, d, f)))
    check("비밀값이 없음", not any(s in said or s in files for s in SECRETS) and "본문은 로그에" not in said, len(LOGS))


# ---------------------------------------------------------------------------
# 무작위 고장
# ---------------------------------------------------------------------------
def _random_prices(rng, days):
    rows, price = [], rng.uniform(20, 200)
    for d in days:
        price *= 1 + rng.gauss(0, 0.01)
        for t in range(d.open_ts, d.close_ts, 60):
            o, price = price, max(5.0, price * (1 + rng.gauss(0, 0.004) + (rng.choice((-0.03, 0.03)) if rng.random() < 0.004 else 0)))
            rows.append((t, round(o, 2), round(max(o, price), 2), round(min(o, price), 2), round(price, 2), 10_000.0, day_number(d.date)))
    return bars_of(rows)


def _round(seed, cycles, stats):
    """한 판. 규칙을 어기면 까닭의 목록을 돌려줍니다."""
    rng = random.Random(seed)
    names = [f"{c * 3}" for c in "ABCDEF"[:rng.randint(2, 6)]]
    slots, budget = rng.randint(1, 4), rng.choice((3_000, 10_000))
    raw = {"limits__max_positions": slots, "limits__position_pct": rng.choice((20, 50, 100)), "real_limits__budget_total": budget,
           "real_limits__max_order_amount": rng.choice((1_000, 5_000)), "real_limits__allow_shared_symbols": rng.random() < 0.5,
           "limits__daily_loss_pct": 20, "limits__orders_per_hour": 60, "limits__orders_per_day": 200,
           "guards__stop_loss__params__pct": rng.choice((0.5, 1, 3)), "methods__swing_repeat__params__up_pct": 0.5,
           "methods__swing_repeat__params__down_pct": 0.5, "guards__no_rebuy_after_stop__on": rng.random() < 0.3}
    w = Live({s: _random_prices(rng, DAYS[:2]) for s in names}, start=False, on=("vwap_reversion", "swing_repeat"), **raw)
    server, problems = w.server, []
    server.fee_pct, server.fee_later, server.lag = 0.1, rng.random() < 0.2, rng.choice((0, 0, 20))
    server.cancel_delay = rng.choice((0, 0, 3, 15))
    server.portion = lambda o, left: rng.choice((left, left, max(1, left // 2), 1, 0))
    for s in names:
        if rng.random() < 0.4:
            server.stock["user"][s] = rng.randint(1, 30)
    costs = {}

    def cost(symbol):
        pos = w.book.ledger.positions.get(symbol)
        costs[symbol] = pos.entry_price if pos else costs.get(symbol) or server.price(symbol)
        return costs[symbol]
    server.limits = {"order": raw["real_limits__max_order_amount"], "budget": budget, "slots": slots, "cost": cost}
    w.hub.start_account()
    w.clock.now = DAYS[0].open_ts + rng.randint(0, 200) * 60
    level = rng.choice((0.02, 0.06, 0.15))

    storm = {"until": 0}                                    # 주문에 오래 답하지 않는 동안(9분을 넘겨 찾기와 묻기까지 가게)

    def chaos(method, path):
        if w.clock.now < storm["until"] and method == "POST" and path == "/api/v1/orders":
            stats["storm"] += 1
            return rng.choice(("lost", "drop"))
        if rng.random() >= level * (3 if method == "POST" else 1):
            return None
        kind = rng.choice(("lost", "lost", "drop", "500", "lost500", "429", "401", "409", "kill_before", "kill_after"))
        stats[kind] += 1
        return kind
    server.chaos = chaos
    real_append = storage.append_jsonl
    disk = {"bad": 0}

    def append(path, record, sync=False):
        if disk["bad"] > 0 and path.endswith((".jsonl",)) and "events" not in path:
            raise OSError(28, "no space")
        real_append(path, record, sync)
        if path.endswith(("orders.jsonl", "ledger.jsonl")) and rng.random() < level / 20:
            stats["kill_write"] += 1
            raise Killed
    storage.append_jsonl = append
    user_orders, user_view = [], None

    def user_acts():
        roll, symbol = rng.random(), rng.choice(names)
        price = server.price(symbol)
        if roll < 0.010:
            user_orders.append(server.user_order(symbol, "BUY", rng.randint(1, 10), round(price * rng.uniform(0.97, 1.0), 2)))
        elif roll < 0.015 and server.stock["user"][symbol] > 0 and not server.open("user", symbol):
            user_orders.append(server.user_order(symbol, "SELL", min(3, server.stock["user"][symbol]), round(price * 1.01, 2)))
        elif roll < 0.05 and server.open("user"):
            server.user_cancel(rng.choice(server.open("user")))
        elif roll < 0.055:
            disk["bad"] = rng.randint(1, 6)
            stats["disk"] += 1
        elif 0.30 < roll < 0.304:
            storm["until"] = w.clock.now + 750
        elif (roll < 0.058 or (roll < 0.10 and w.store.run_state(AID).buy_paused)) and w.hub._is_on(AID):
            w.hub.pause_buy(AID, not w.store.run_state(AID).buy_paused)
        elif roll < 0.063 and w.held:
            w.hub.sell(AID, rng.choice(list(w.held)))
        elif roll < 0.064:
            w.hub.stop_account()
        elif roll < 0.066 and w.hub._is_on(AID):
            w.hub.sell_all_stop()
        elif roll < 0.20 and not w.hub._is_on(AID):
            w.hub.start_account(acknowledge=True)
        elif roll < 0.25:
            for row in w.hub.snapshot()["orders"]:
                if row["state"] == "ask":
                    truth = next((f["order_id"] for f in row["found"] if server.orders[f["order_id"]]["key"] == row["id"]), None)
                    w.hub.resolve(row["id"], truth is not None, truth)
                    stats["asked"] += 1

    def settled():
        """서버의 체결이 모두 장부에 있어야 하는 때인지."""
        return not w.desk.orders and not w.desk.unsaved and not server.open("bot")

    def one(step):
        nonlocal user_view
        disk["bad"] = max(0, disk["bad"] - 1)
        try:
            if step:
                user_acts()
        except AccountError:
            pass
        except Killed:
            w.reopen()
        user_view = {o["id"]: o["filled"] for o in user_orders}
        try:
            w.once(rng.choice((5, 5, 5, 7, 20, 60)) if step else 5)
        except Killed:
            stats["restart"] += 1
            if rng.random() < 0.2:
                w.clock.now += rng.choice((30, 400, 700))
            w.reopen()
        stop = w.store.run_state(AID).auto_stop
        if stop:
            stats["stop_" + stop["code"]] += 1
            if stop["code"] in ("CRASH", "CORRUPT"):
                problems.append(f"오류로 멈춤 {stop} {[m for m in LOGS if '오류로 멈' in m][-1:]}")
        if server.bad:
            problems.append(f"서버가 본 위반 {server.bad[:3]}")
        for s in names:
            if w.held.get(s, 0) > server.stock["bot"][s] + sum(o["filled"] for o in w.bot_orders("SELL") if o["symbol"] == s):
                problems.append(f"{s} 장부가 산 것보다 많음")
            if server.stock["user"][s] < 0:
                problems.append("사용자의 주식이 줄어듦")
        if settled() and not server.faults and w.held != w.true() and w.hub._is_on(AID) is not None and not w.hub._disk_bad:
            problems.append(f"장부 {w.held} ≠ 서버 {w.true()}")
        if w.book.ledger.cash < -0.01:
            problems.append("현금이 음수")
        return not problems

    try:
        for n in range(cycles):
            stats["cycles"] += 1
            if w.clock.now >= DAYS[0].close_ts + 1200 and w.clock.now < DAYS[1].open_ts - 60:
                w.clock.now = DAYS[1].open_ts - 60
            if not one(True):
                return [f"{n}번째 바퀴: {p}" for p in problems[:3]]
        # 고장을 끄고 정리: 켜진 채로 모두 팔고 끄기까지 끝나야 합니다
        server.chaos, server.portion, level = None, None, 0
        storage.append_jsonl = real_append
        if w.clock.now >= DAYS[1].close_ts - 3600:
            w.clock.now = DAYS[1].close_ts - 3600
        for o in user_orders:
            server.user_cancel(o)
        w.hub.stop_account()
        for _n in range(200):
            for row in w.hub.snapshot()["orders"]:
                if row["state"] == "ask":
                    truth = next((f["order_id"] for f in row["found"] if server.orders[f["order_id"]]["key"] == row["id"]), None)
                    w.hub.resolve(row["id"], truth is not None, truth)
            if not one(False):
                return [f"정리 중: {p}" for p in problems[:3]]
            if not w.desk.orders:
                break
        if w.desk.orders or w.held != w.true() or server.open("bot"):
            return [f"끝난 뒤 남음 주문 {len(w.desk.orders)} 장부 {w.held} 서버 {w.true()}"]
        stats["orders"] += len(w.bot_orders())
        stats["fills"] += sum(o["filled"] > 0 for o in w.bot_orders())
        w.reopen()
        if w.held != w.true():
            return ["다시 읽은 장부가 서버와 다름"]
        return []
    finally:
        storage.append_jsonl = real_append


def test_chaos():
    """무작위 고장: 응답 유실·5xx·429·토큰·꺼짐·디스크·사용자 행동을 섞어 규칙을 지키는지"""
    real_fsync, os.fsync = os.fsync, lambda fd: None        # 시험에서는 디스크를 기다리지 않습니다
    stats, failed = Counter(), []
    try:
        for n in range(ARGS.rounds):
            found = _round(ARGS.seed + n, ARGS.cycles, stats)
            if found:
                failed.append((ARGS.seed + n, found))
    finally:
        os.fsync = real_fsync
    print(f"      씨앗 {ARGS.seed}부터 {ARGS.rounds}판, {dict(stats)}")
    check(f"{stats['cycles']}바퀴 동안 어긴 규칙 없음", not failed, failed[:4])
    check("실제로 주문·체결·재시작·고장이 있었음", stats["orders"] > 20 and stats["fills"] > 10 and stats["restart"] > 5 and stats["lost"] > 5, stats)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("names", nargs="*")
    parser.add_argument("--rounds", type=int, default=ARGS.rounds)
    parser.add_argument("--cycles", type=int, default=ARGS.cycles)
    parser.add_argument("--seed", type=int, default=ARGS.seed)
    ARGS = parser.parse_args()
    every = [f for name, f in list(globals().items()) if name.startswith("test_") and callable(f)]      # 적은 순서대로
    assert not set(ARGS.names) - {t.__name__ for t in every}, "없는 시험 이름"
    try:
        code = finish([t for t in every if not ARGS.names or t.__name__ in ARGS.names])
    finally:
        shutil.rmtree(TEMP, ignore_errors=True)
        shutil.rmtree(paper.TEMP, ignore_errors=True)
    sys.exit(code)
