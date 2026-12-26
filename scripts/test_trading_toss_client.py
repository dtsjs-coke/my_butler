"""
토스 공유 연결(core/trading/toss_client.py)과 옛 TossBroker 의 전송부 검증 — 가짜 토스 서버만 씁니다. 설계 8.1장, ADR-0022

  1. 스레드 20개가 토큰 1번만 발급        2. 401 코드별 재시도 1번        3. 주문은 처리되지 않은 것이 확실할 때만 다시 보냄
  4. 토큰 다툼                          5. 429 와 응답 헤더의 한도      6. 우선순위와 그룹 한도
  7. 키 바꾸기                          8. 옛 TossBroker 여러 개가 토큰을 함께 씀, 반환값 그대로
  9. 로그·예외·표시 문구에 비밀값 없음    10. 전송 설정(TLS, redirect, 주소), import 규칙

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_toss_client.py
"""
import contextlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest import mock

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import test_trading_engine as h  # noqa: E402  (소켓 차단, 운영 data/ 해시)
import requests  # noqa: E402

REAL_HTTP = []


def _blocked_request(self, method, url, *a, **kw):
    REAL_HTTP.append((method, str(url).split("?")[0]))
    raise RuntimeError("테스트: 네트워크 금지")


requests.sessions.Session.request = _blocked_request

import core.vwap.config_manager as cm_module  # noqa: E402

cm_module.DATA_DIR = tempfile.mkdtemp(prefix="trading_toss_test_")
cm_module.CONFIG_PATH = os.path.join(cm_module.DATA_DIR, "vwap_config.json")
cm_module.TRADES_PATH = os.path.join(cm_module.DATA_DIR, "vwap_trades.json")
cm_module.VwapConfigManager.load_config = staticmethod(lambda *a, **k: {"real_ticker": "AAA"})

from core.trading import toss_client as tc  # noqa: E402
from core.trading.toss_client import RateLimiter, TossClient, TossCredentials, TossError, TossNetworkError  # noqa: E402
from core.vwap import broker as broker_module  # noqa: E402
from core.vwap.broker import TossBroker, VirtualBroker  # noqa: E402

check, raises = h.check, h.raises
ID, SECRET, ACCOUNT = "tsck_live_testclient", "test-secret-value", "90817263"
BODY_MARK = "BODYMARK-should-not-leak"


class Resp:
    def __init__(self, status, payload=None, headers=None, broken=False):
        self.status_code, self.payload, self.headers, self.broken = status, payload, headers or {}, broken
        self.text = BODY_MARK if broken else json.dumps(payload)

    def json(self):
        if self.broken:
            raise ValueError(f"cannot parse {BODY_MARK}")
        return self.payload


def ok(result):
    return Resp(200, {"result": result})


def error(status, code, headers=None, data=None):
    return Resp(status, {"error": {"requestId": "r", "code": code, "message": BODY_MARK, "data": data}}, headers)


class FakeToss:
    """토큰을 하나만 인정하는 가짜 서버. script 에 넣은 응답(또는 예외, 함수)을 차례로 쓰고, 비면 정상 응답을 줍니다."""

    def __init__(self, issue_delay=0.0, issue_error=None):
        self.lock = threading.Lock()
        self.issue_delay, self.issue_error = issue_delay, issue_error
        self.issued, self.valid, self.calls, self.script = [], {}, [], []
        self.serial = 0

    def issue(self, client_id):
        with self.lock:
            self.serial += 1
            token = f"tok-{client_id}-{self.serial}"
            self.issued.append(client_id)
            self.valid[client_id] = token
        return token

    def __call__(self, method, url, headers=None, params=None, json=None, data=None, timeout=None):
        if url.endswith("/oauth2/token"):
            time.sleep(self.issue_delay)
            if self.issue_error:
                with self.lock:
                    self.issued.append(data["client_id"])
                if isinstance(self.issue_error, Exception):
                    raise self.issue_error
                return self.issue_error
            return Resp(200, {"access_token": self.issue(data["client_id"]), "expires_in": 86400})
        token = headers["Authorization"][len("Bearer "):]
        with self.lock:
            self.calls.append({"at": time.monotonic(), "method": method, "path": url[len(tc.BASE_URL):], "token": token,
                               "params": params, "body": json, "account": headers.get("X-Tossinvest-Account")})
            step = self.script.pop(0) if self.script else None
        if callable(step) and not isinstance(step, type):
            step = step()
        if isinstance(step, Exception):
            raise step
        if step is not None:
            return step
        if token not in self.valid.values():
            return error(401, "token-revoked")
        return ok({"n": len(self.calls)})


def make_client(server, rates=None):
    client = TossClient(transport=server, rates=rates)
    client.configure(ID, SECRET, ACCOUNT)
    return client


def get(client, priority=tc.NORMAL, group="MARKET_DATA"):
    return client.request("GET", "/api/v1/prices", group=group, priority=priority)


def order(client, priority=tc.ORDER):
    return client.request("POST", "/api/v1/orders", group="ORDER", priority=priority, account=True,
                          body={"symbol": "AAA", "clientOrderId": "bt-1"})


def in_threads(count, work):
    results, gate = [None] * count, threading.Barrier(count)

    def run(i):
        gate.wait()
        try:
            results[i] = work(i)
        except Exception as e:
            results[i] = e
    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


class FakeTime:
    """toss_client 안의 시계만 바꿉니다."""

    gmtime = staticmethod(time.gmtime)

    def __init__(self):
        self.now = 1_000_000.0

    def monotonic(self):
        return self.now

    time = monotonic


# ---------------------------------------------------------------------------
def test_single_issue():
    """1. 스레드 20개가 토큰 1번만 발급"""
    server = FakeToss(issue_delay=0.2)
    client = make_client(server, {**tc.GROUP_RATES, "MARKET_DATA": 40})
    results = in_threads(20, lambda i: get(client, i % 3 + 1))
    check("동시에 20개 요청 → 발급 1번, 모두 성공", len(server.issued) == 1 and all(r.outcome == "ok" for r in results),
          f"{len(server.issued)} {results[:3]}")
    old = server.valid[ID]
    server.issue(ID)                                         # 밖에서 새 토큰을 받아 우리 토큰이 무효가 됨
    server.issued.clear()
    together = threading.Barrier(20)

    def revoked():                                           # 20개가 모두 옛 토큰으로 보낸 뒤에 함께 401 을 받음
        together.wait(10)
        return error(401, "token-revoked")
    server.script = [revoked] * 20
    results = in_threads(20, lambda i: get(client, 2))
    check("20개가 한꺼번에 401 → 재발급 1번, 모두 성공",
          len(server.issued) == 1 and all(r.outcome == "ok" for r in results), f"{len(server.issued)} {results[:3]}")
    check("무효가 된 토큰은 다시 쓰지 않음", server.valid[ID] != old and server.calls[-1]["token"] == server.valid[ID])

    for priority in (tc.NORMAL, tc.LIVE):
        server = FakeToss(issue_delay=0.2, issue_error=Resp(500, {"error": "server_error"}))
        client = make_client(server)
        results = in_threads(20, lambda i: get(client, priority))
        check(f"발급 실패도 함께 씀 (우선순위 {priority}): 발급 1번, 모두 unavailable, 요청은 보내지 않음",
              len(server.issued) == 1 and all(r.outcome == "unavailable" for r in results) and not server.calls,
              f"{len(server.issued)} {results[0]}")
    get(client, tc.NORMAL)
    check("실패 직후 가상·화면은 다시 발급하지 않음", len(server.issued) == 1)
    get(client, tc.LIVE)
    check("실거래는 바로 다시 시도", len(server.issued) == 2)

    clock = FakeTime()
    with mock.patch.object(tc, "time", clock):
        server = FakeToss()
        client = make_client(server)
        get(client)
        clock.now += 86400 - 61
        get(client)
        before = len(server.issued)
        clock.now += 2
        get(client)
        check("만료 60초 전부터 미리 바꿈", (before, len(server.issued)) == (1, 2), str((before, len(server.issued))))


def test_401():
    """2. 401 코드별 재시도"""
    for code in tc.TOKEN_ERROR_CODES:
        server = FakeToss()
        server.script = [error(401, code)]
        r = order(make_client(server))
        check(f"{code}: 새로 받아 한 번 다시 보내 성공", r.outcome == "ok" and len(server.issued) == 2 and len(server.calls) == 2
              and server.calls[0]["body"] == server.calls[1]["body"] and server.calls[0]["token"] != server.calls[1]["token"], str(r))
        server = FakeToss()
        server.script = [error(401, code) for _ in range(5)]
        r = order(make_client(server))
        check(f"{code} 가 계속되면 두 번에서 멈춤", r.outcome == "unavailable" and r.status == 401 and len(server.calls) == 2, str(r))
    for status, code in ((401, "edge-blocked"), (401, "login-user-not-found"), (401, ""), (403, "ip-not-allowed"), (403, "forbidden")):
        server = FakeToss()
        server.script = [error(status, code)]
        r = get(make_client(server))
        check(f"{status} {code or '(코드 없음)'}: 다시 보내지 않고 발급도 안 함",
              r.outcome == "rejected" and len(server.calls) == 1 and len(server.issued) == 1, str(r))

    server = FakeToss()
    client = make_client(server)

    def replaced_meanwhile():
        client.adopt_token(client._credentials, server.issue(ID), time.time() + 3600)
        return error(401, "token-revoked")
    server.script = [replaced_meanwhile]
    r = get(client)
    check("내 토큰이 이미 바뀌었으면 발급 없이 새 토큰으로 보냄",
          r.outcome == "ok" and server.calls[1]["token"] == server.valid[ID] and len(server.issued) == 2, f"{r} {server.issued}")

    server = FakeToss()
    client = make_client(server)
    get(client)
    server.issue_error = Resp(401, {"error": "invalid_client"})
    server.script = [error(401, "expired-token")]
    r = order(client)
    check("재발급이 실패하면 unavailable, 다시 보내지 않음", r.outcome == "unavailable" and len(server.calls) == 2, str(r))


def test_outcomes():
    """3. 결과 구분, 주문을 다시 보내지 않는 경우"""
    cases = [
        ("시간 초과", requests.exceptions.ReadTimeout("t"), "unknown", 0),
        ("연결 끊김", requests.exceptions.ConnectionError("c"), "unknown", 0),
        ("HTTP 500", error(500, "internal-error"), "unknown", 500),
        ("HTTP 503 본문 깨짐", Resp(503, broken=True), "unknown", 503),
        ("200 본문 깨짐", Resp(200, broken=True), "unknown", 200),
        ("200 인데 result 없음", Resp(200, {}), "unknown", 200),
        ("200 인데 목록", Resp(200, []), "unknown", 200),
        ("302 redirect", Resp(302, {}), "unknown", 302),
        ("408", Resp(408, {}), "unknown", 408),
        ("409 처리 중", error(409, "request-in-progress"), "unknown", 409),
        ("409 반대 주문", error(409, "opposite-pending-order-exists"), "rejected", 409),
        ("422 돈 부족", error(422, "insufficient-buying-power"), "rejected", 422),
        ("400 본문 깨짐", Resp(400, broken=True), "rejected", 400),
    ]
    for name, step, outcome, status in cases:
        server = FakeToss()
        server.script = [step]
        r = order(make_client(server))
        check(f"{name} → {outcome}, 한 번만 보냄", (r.outcome, r.status, len(server.calls)) == (outcome, status, 1), str(r))
    server = FakeToss()
    server.script = [error(400, "invalid-request", data={"tickSize": "100"}), ok({"orderId": "o1"}), Resp(204, broken=True)]
    client = make_client(server)
    r = order(client)
    check("거부의 해결 힌트를 돌려줌", r.code == "invalid-request" and r.data == {"tickSize": "100"})
    r = order(client)
    check("성공은 result 부분만, 계좌 헤더 포함", r.outcome == "ok" and r.data == {"orderId": "o1"} and server.calls[-1]["account"] == ACCOUNT)
    check("204 는 성공", order(client).outcome == "ok")
    get(client)
    check("시세 조회에는 계좌를 보내지 않음", server.calls[-1]["account"] is None)
    r = TossClient(transport=server).request("GET", "/api/v1/prices", group="MARKET_DATA", priority=2)
    check("키가 없으면 unavailable", (r.outcome, r.code) == ("unavailable", "not-configured"))
    server = FakeToss(issue_error=requests.exceptions.ConnectTimeout("t"))
    r = order(make_client(server))
    check("발급이 시간 초과면 주문은 보내지 않았으므로 unknown 이 아니라 unavailable", r.outcome == "unavailable" and not server.calls, str(r))


def test_conflict():
    """4. 토큰 다툼"""
    clock, server, alerts = FakeTime(), FakeToss(), []
    with mock.patch.object(tc, "time", clock):
        client = make_client(server)
        client.on_conflict = alerts.append

        def outside_issue():                                 # 다른 기기가 같은 키로 발급
            server.valid[ID] = "outside"
            clock.now += 5
        get(client)
        for _ in range(2):
            outside_issue()
            check("두 번까지는 바로 다시 받음", get(client).outcome == "ok")
        outside_issue()
        count = len(server.issued)
        r = get(client)
        check("세 번째: 발급을 멈추고 알림 1번", (r.outcome, r.status, len(server.issued), len(alerts)) == ("unavailable", 401, count, 1),
              f"{r} {alerts}")
        check("알림 문구에 TOKEN_CONFLICT", "TOKEN_CONFLICT" in alerts[0])
        check("화면 조회는 계속 unavailable", get(client).code == "token-conflict" and len(server.issued) == count)
        check("실거래도 마지막 발급 뒤 1분 안에는 기다림", get(client, tc.LIVE).outcome == "unavailable" and len(server.issued) == count)
        clock.now += 60
        check("1분이 지나도 화면 조회는 발급하지 않음", get(client).outcome == "unavailable" and len(server.issued) == count)
        check("실거래 주문은 1분에 한 번 다시 받음", order(client).outcome == "ok" and len(server.issued) == count + 1)
        check("그 토큰은 화면 조회도 함께 씀", get(client).outcome == "ok" and len(server.issued) == count + 1)
        outside_issue()
        check("다시 밀려나면 1분을 기다림", order(client).outcome == "unavailable" and len(server.issued) == count + 1)
        check("다툼이 이어지는 동안 알림은 1번", len(alerts) == 1)
        clock.now += 700
        check("10분 뒤 풀림", get(client).outcome == "ok" and len(alerts) == 1)

        client = make_client(server)
        client.on_conflict = alerts.append
        alerts.clear()
        get(client)
        for _ in range(4):
            clock.now += 5
            server.script = [error(401, "expired-token")]
            get(client)
        check("만료는 다툼으로 세지 않음", not alerts)


def test_429():
    """5. 429 와 응답 헤더의 한도"""
    server = FakeToss()
    client = make_client(server)
    get(client)
    server.script = [error(429, "rate-limit-exceeded", {"Retry-After": "0.5"})]
    done = []
    slow = threading.Thread(target=lambda: done.append((order(client), time.monotonic())))
    start = time.monotonic()
    slow.start()
    time.sleep(0.1)
    r = get(client)
    check("한 그룹이 쉬는 동안 다른 그룹은 바로 나감", r.outcome == "ok" and time.monotonic() - start < 0.4 and not done)
    slow.join(10)
    check("Retry-After 만큼 쉬고 같은 주문을 다시 보냄", done[0][0].outcome == "ok" and 0.5 <= done[0][1] - start < 1.5
          and [c["body"] for c in server.calls if c["path"].endswith("orders")] == [{"symbol": "AAA", "clientOrderId": "bt-1"}] * 2)
    server.script = [error(429, "edge-rate-limit-exceeded", {"Retry-After": "30"})]
    start = time.monotonic()
    r = get(client, tc.LIVE)
    check("기다림 상한보다 오래 쉬어야 하면 바로 unavailable", (r.outcome, r.status) == ("unavailable", 429) and time.monotonic() - start < 1, str(r))
    sent = len(server.calls)
    r = get(client, tc.ORDER)
    check("쉬는 그룹에는 새 요청도 보내지 않음", r.outcome == "unavailable" and len(server.calls) == sent)

    clock, limiter = FakeTime(), RateLimiter({"G": 10})
    group = limiter._groups["G"]
    with mock.patch.object(tc, "time", clock), mock.patch.object(tc.random, "uniform", lambda a, b: 0.0):
        delays = []
        for _ in range(7):
            limiter.feedback("G", 429, {})
            limiter.feedback("G", 429, {})                    # 같은 때 함께 받은 429
            delays.append(group.paused_until - clock.now)
            clock.now = group.paused_until
        check("Retry-After 가 없으면 1초부터 두 배씩, 최대 30초", delays == [1, 2, 4, 8, 16, 30, 30], str(delays))
        limiter.feedback("G", 200, {})
        limiter.feedback("G", 429, {"Retry-After": "nan"})
        check("성공하면 1초부터 다시, 이상한 값은 무시", group.paused_until - clock.now == 1)
        clock.now += 1
        limiter.feedback("G", 429, {"Retry-After": "86400"})
        check("아주 긴 Retry-After 는 60초 뒤 한 번 확인", group.paused_until - clock.now == 60)
        limiter.feedback("G", 200, {"X-RateLimit-Limit": "5"})
        low = limiter._rate("G", group)
        limiter.feedback("G", 200, {"X-RateLimit-Limit": "100"})
        check("알려 준 한도가 작으면 그 80%, 커지면 우리 값까지만", (low, limiter._rate("G", group)) == (4, 10), str(low))
        limiter = RateLimiter()
        clock.now = 5 * 60.0                                  # 1970-01-01 09:05 KST
        peak = limiter._rate("ORDER_INFO", limiter._groups["ORDER_INFO"])
        clock.now = 10 * 60.0
        check("ORDER_INFO 는 09:00~09:10 에 2, 그 밖에는 4", (peak, limiter._rate("ORDER_INFO", limiter._groups["ORDER_INFO"])) == (2, 4))


def test_priority():
    """6. 우선순위와 그룹 한도"""
    limiter = RateLimiter({"G": 5, "H": 20, "SLOW": 0.8})
    for _ in range(5):
        limiter.acquire("G", 2, 1)
    order_sent, threads = [], []
    for priority in (3, 2, 1, 0):
        t = threading.Thread(target=lambda p=priority: (limiter.acquire("G", p, 5), order_sent.append(p)))
        t.start()
        threads.append(t)
        time.sleep(0.05)
    for t in threads:
        t.join(10)
    check("기다리는 요청은 낮은 숫자부터", order_sent == [0, 1, 2, 3], str(order_sent))

    times = []
    in_threads(30, lambda i: (limiter.acquire("H", 2, 10), times.append(time.monotonic())))
    times.sort()
    worst = max(sum(1 for t in times if s <= t < s + 0.95) for s in times)
    check("어느 1초를 잘라도 한도를 넘지 않음", worst <= 20, str(worst))

    limiter = RateLimiter({"H": 10, "SLOW": 0.8})
    waits = [limiter.acquire("H", tc.DOWNLOAD, 0.2) for _ in range(6)]
    check("내려받기는 한도의 절반까지만", all(w is not None for w in waits[:5]) and waits[5] is None, str(waits))
    check("남은 절반은 다른 요청이 바로 씀", all(limiter.acquire("H", 2, 0) is not None for _ in range(5)))
    start = time.monotonic()
    limiter.acquire("SLOW", 2, 5)
    limiter.acquire("SLOW", 2, 5)
    check("초당 0.8번은 1.25초 간격", 1.2 <= time.monotonic() - start < 1.8)
    check("기다림 상한을 넘으면 None", limiter.acquire("SLOW", 1, 0.1) is None)
    check("기다림 상한: 실거래 5초, 가상 20초, 내려받기 60초", tc.MAX_WAIT_SEC == {0: 5, 1: 5, 2: 20, 3: 60})


def test_configure():
    """7. 키 바꾸기"""
    server = FakeToss()
    client = make_client(server)
    get(client)
    client.configure(ID, SECRET, ACCOUNT)
    get(client)
    client.configure(ID, SECRET, "2")
    r = order(client)
    check("같은 키면 토큰을 그대로 쓰고 계좌만 바뀜", len(server.issued) == 1 and r.outcome == "ok" and server.calls[-1]["account"] == "2")
    old = TossCredentials(ID, SECRET, "2")
    client.configure("new-id", "new-secret", "3")
    check("키가 바뀌면 옛 토큰을 버림", client.peek_token(old) == ("", 0.0))
    get(client)
    check("새 키로 다시 받음", server.issued[-1] == "new-id" and server.calls[-1]["token"] == server.valid["new-id"])
    client.configure("", "", "")
    check("키를 지우면 configured 가 False", not client.configured and get(client).outcome == "unavailable")

    server = FakeToss(issue_delay=0.4)
    client = make_client(server)
    late = []
    t = threading.Thread(target=lambda: late.append(get(client)))
    t.start()
    time.sleep(0.1)
    client.configure("new-id", "new-secret", "3")
    r = get(client)
    t.join(10)
    current = client.peek_token(client._credentials)[0]
    check("발급 중에 키가 바뀜: 늦게 온 옛 키의 응답이 새 토큰을 덮지 않음",
          r.outcome == "ok" and current == server.valid["new-id"], f"{r}")
    check("옛 키로 기다리던 요청은 보내지 않음", late[0].code == "key-changed" and len(server.calls) == 1, str(late))


@contextlib.contextmanager
def shared(server):
    """진짜 공유 연결을 새로 만들고, 그 전송만 가짜 서버로 바꿉니다(TossBroker 가 공유 연결을 거치는지까지 확인)."""
    client = TossClient(transport=server)
    with mock.patch.object(tc, "_client", client):
        yield client


def quiet(work):
    with contextlib.redirect_stdout(io.StringIO()):
        return work()


def test_old_broker():
    """8. 옛 TossBroker"""
    server = FakeToss()
    with shared(server) as client:
        a, b = TossBroker(ID, SECRET, ACCOUNT), TossBroker(ID, SECRET, ACCOUNT)
        levels = []
        real_exchange = client.exchange
        client.exchange = lambda *args, **kw: (levels.append(kw["priority"]), real_exchange(*args, **kw))[1]

        def work():
            for broker in (a, b, a, b):
                server.script = [ok([{"symbol": "AAA", "lastPrice": "12.5"}])]
                yield broker.get_current_prices(["AAA"])
        check("두 브로커가 번갈아 써도 발급 1번", quiet(lambda: list(work())) == [{"AAA": 12.5}] * 4 and len(server.issued) == 1)
        server.valid[ID] = "outside"
        server.calls.clear()
        server.script = [None, ok({"orderId": "o9"})]
        oid = quiet(lambda: a.place_order("AAA", "SELL", 0.0, 3, "MARKET", client_order_id="key-1"))
        check("토큰이 무효면 새로 받아 같은 주문을 한 번 더 보냄", oid == "o9" and a.last_place_order_outcome == "ok"
              and [c["body"] for c in server.calls] == [{"symbol": "AAA", "side": "SELL", "quantity": 3, "orderType": "MARKET",
                                                          "clientOrderId": "key-1"}] * 2, str(server.calls))
        check("다른 브로커도 새 토큰을 그대로 씀", b.access_token == a.access_token == server.valid[ID] and len(server.issued) == 2)
        server.script = [Resp(200, {"result": {}})]
        check("취소 성공은 True, 계좌와 빈 본문을 보냄", quiet(lambda: a.cancel_order("o9")) is True and server.calls[-1]["body"] == {}
              and server.calls[-1]["account"] == ACCOUNT and server.calls[-1]["path"] == "/api/v1/orders/o9/cancel")

        outcomes = []
        for step in (error(422, "stock-restricted"), error(500, "internal-error"), error(409, "request-in-progress"),
                     requests.exceptions.ReadTimeout("t"), error(401, "edge-blocked"), error(429, "rate-limit-exceeded", {"Retry-After": "0.01"})):
            server.calls.clear()
            server.script = [step]
            result = quiet(lambda: a.place_order("AAA", "BUY", 1.0, 1))
            outcomes.append((result, a.last_place_order_outcome, len(server.calls)))
        check("주문 실패의 구분은 예전과 같고 한 번만 보냄", outcomes == [("", "rejected", 1), ("", "unknown", 1), ("", "unknown", 1),
                                                          ("", "unknown", 1), ("", "rejected", 1), ("", "rejected", 1)], str(outcomes))
        server.script = [Resp(302, {})]
        moved = quiet(lambda: a.place_order("AAA", "BUY", 1.0, 1))
        check("주문에 redirect 가 오면 따라가지 않고 '모름'으로 둠", moved == "" and a.last_place_order_outcome == "unknown")
        server.script = [ok({"cashBuyingPower": "10.5"}), ok({"items": [{"symbol": "AAA", "quantity": "2", "averagePurchasePrice": "5"}]})]
        check("잔고", quiet(a.get_balance) == {"cash": 10.5, "holdings": {"AAA": {"qty": 2.0, "entry_price": 5.0}}})
        server.script = [error(500, "internal-error")]
        check("잔고 실패는 error 표시", quiet(a.get_balance) == {"cash": 0.0, "holdings": {}, "error": True})
        server.script = [error(500, "internal-error")]
        check("미체결 실패 표시", quiet(lambda: a.get_open_orders("AAA")) == [] and a.last_open_orders_failed is True)
        server.script = [error(404, "order-not-found")]
        check("주문 상세 실패는 None", quiet(lambda: a.get_order("x")) is None)

        levels.clear()
        candle = {"timestamp": "2026-01-05T09:00:00+09:00", "openPrice": "1", "highPrice": "1", "lowPrice": "1", "closePrice": "1", "volume": "1"}
        virtual = VirtualBroker(1000.0, a)
        server.script = [ok({"candles": [candle]}), ok({"candles": [candle]}), ok({"orderId": "o1"}), ok({"orders": []})]
        frames = quiet(lambda: (virtual.get_candles("AAA", "1m", 1), a.get_candles("AAA", "1m", 1)))
        quiet(lambda: (a.place_order("AAA", "BUY", 1.0, 1), a.get_open_orders("AAA")))
        check("우선순위: 가상 시세 2, 실거래 시세 1, 주문 0, 미체결 1", levels == [2, 1, 0, 1], str(levels))
        levels.clear()
        server.script = [ok([{"symbol": "AAA", "lastPrice": "1"}])] * 2
        with broker_module.background_calls():
            quiet(lambda: a.get_current_price("AAA"))
        quiet(lambda: a.get_current_price("AAA"))
        check("화면 조회(background_calls)는 2, 벗어나면 다시 1", levels == [2, 1], str(levels))
        check("봉 출처는 toss", all(len(f) == 1 for f in frames) and a.last_candles_source == "toss")

    server = FakeToss(issue_error=Resp(401, {"error": "invalid_client"}))
    with shared(server):
        a, b = TossBroker(ID, SECRET, ACCOUNT), TossBroker(ID, SECRET, ACCOUNT)
        check("발급 거부는 예외로 드러나고 표시가 켜짐", raises(TossError, lambda: quiet(lambda: a.get_current_price("AAA"))) and a.mock_mode)
        check("발급 거부 뒤 주문도 예외, 보내지 않음", raises(TossError, lambda: quiet(lambda: a.place_order("AAA", "BUY", 1.0, 1))) and not server.calls)
        server.issue_error = requests.exceptions.ConnectTimeout("t")
        check("발급이 끊기면 requests 예외로 분류됨(화면의 502 안내 유지)",
              raises(requests.exceptions.RequestException, lambda: quiet(lambda: a.get_current_price("AAA"))))
        server.issue_error = None
        quiet(b._ensure_token)
        quiet(a._ensure_token)
        check("다른 브로커가 받은 토큰으로도 실패 표시가 꺼짐", a.mock_mode is False)

    server = FakeToss()
    with shared(server) as client:
        stale = TossBroker(ID, SECRET, ACCOUNT)
        TossBroker("new-id", "new-secret", "3")
        server.script = [ok({"orders": []}), ok({"n": 1})]
        quiet(lambda: stale.get_open_orders("AAA"))
        client.request("GET", "/api/v1/holdings", group="ASSET", priority=2, account=True)
        check("설정이 바뀐 뒤 남은 옛 브로커는 자기 키와 계좌만 쓰고, 공유 연결의 새 키를 되돌리지 않음",
              [(c["token"], c["account"]) for c in server.calls] == [(server.valid[ID], ACCOUNT), (server.valid["new-id"], "3")],
              str(len(server.calls)))
        TossBroker("", "", "")
        check("키 없는 모의 브로커는 공유 연결을 건드리지 않음", client.configured)
    check("시험이 requests 를 바꿔도 진짜 공유 연결은 그대로", broker_module._shared_client() is tc.get_toss_client())


def test_no_secrets():
    """9. 비밀값이 새지 않음"""
    logs, screen, shown = io.StringIO(), io.StringIO(), []
    handler = logging.StreamHandler(logs)
    lg = logging.getLogger("vwap_bot")
    before = lg.level
    lg.addHandler(handler)
    lg.setLevel(logging.DEBUG)

    def leaky():
        return requests.exceptions.InvalidHeader(f"bad header Bearer tok-{ID}-1 {ACCOUNT} {SECRET} {BODY_MARK}")
    steps = [leaky, lambda: error(500, "internal-error"), lambda: error(422, f"{BODY_MARK} {SECRET}"), lambda: Resp(200, broken=True),
             lambda: Resp(400, {"error": BODY_MARK + " 1"}), lambda: ok({"cashBuyingPower": BODY_MARK, "items": [{"symbol": "A", "quantity": BODY_MARK}],
                                                                "orders": [{"price": BODY_MARK}], "candles": [{"timestamp": BODY_MARK}]})]
    try:
        with contextlib.redirect_stdout(screen), contextlib.redirect_stderr(screen):
            for step in steps:
                server = FakeToss()
                with shared(server) as client:
                    broker = TossBroker(ID, SECRET, ACCOUNT)
                    broker._fetch_yahoo_candles = lambda *a, **k: broker_module.pd.DataFrame()
                    for work in (broker.get_balance, lambda: broker.get_candles("AAA", "1m", 5), lambda: broker.place_order("AAA", "BUY", 1.0, 1),
                                 lambda: broker.cancel_order("x"), lambda: broker.get_open_orders("AAA"), lambda: broker.get_order("x"),
                                 lambda: broker.get_current_price("AAA"), lambda: broker.get_current_prices(["AAA"])):
                        server.script = [step() for _ in range(4)]
                        work()
                    server.script = [step()]
                    result = order(client)
                    shown += [repr(result), result.message, repr(client._credentials), repr(client._boxes[(ID, SECRET)].current)]
            for failure in (leaky(), Resp(401, {"error": f"invalid {SECRET}", "error_description": BODY_MARK}), Resp(200, broken=True),
                            Resp(200, {"access_token": None, "expires_in": BODY_MARK})):
                with shared(FakeToss(issue_error=failure)) as client:
                    broker = TossBroker(ID, SECRET, ACCOUNT)
                    try:
                        broker.get_current_price("AAA")
                        shown.append("예외가 나야 함")
                    except TossError as e:
                        shown += [str(e), repr(e), traceback.format_exc()]
                    shown.append(repr(get(client)))
            clock = FakeTime()
            with mock.patch.object(tc, "time", clock):
                server = FakeToss()
                client = make_client(server)
                for _ in range(4):
                    clock.now += 5
                    get(client)
                    server.valid[ID] = "outside"
    finally:
        lg.removeHandler(handler)
        lg.setLevel(before)
    everything = "\n".join([logs.getvalue(), screen.getvalue(), *shown])
    found = [name for name, value in (("키", ID), ("비밀키", SECRET), ("토큰", "tok-"), ("계좌", ACCOUNT), ("본문", BODY_MARK)) if value in everything]
    check("로그·화면·예외·표시 문구에 비밀값과 본문 없음", not found, str(found))
    check("발급 실패가 모두 예외로 드러남", "예외가 나야 함" not in shown)
    check("로그에 그룹·경로·상태·시간은 남음", "ORDER POST /api/v1/orders HTTP 500" in logs.getvalue() and "/orders/*/cancel" in logs.getvalue()
          and "TOKEN_CONFLICT" in logs.getvalue(), logs.getvalue()[:300])


def test_transport():
    """10. 전송 설정과 import 규칙"""
    seen = []

    def fake(self, method, url, **kw):
        seen.append((self, method, url, kw))
        return Resp(200, {"access_token": "t", "expires_in": 3600}) if url.endswith("token") else ok({})
    with mock.patch.object(requests.sessions.Session, "request", fake):
        client = TossClient()
        client.configure(ID, SECRET, ACCOUNT)
        check("진짜 전송 경로로 성공", get(client).outcome == "ok" and get(client).outcome == "ok")
        check("TLS 검증, redirect 안 따라감, 시간 제한, 정해진 주소",
              all(kw["verify"] is True and kw["allow_redirects"] is False and kw["timeout"] and url.startswith("https://openapi.tossinvest.com/")
                  for _s, _m, url, kw in seen))
        check("같은 스레드는 연결을 다시 씀", len({id(s) for s, *_ in seen}) == 1)
        other = threading.Thread(target=lambda: get(client))
        other.start()
        other.join(10)
        check("다른 스레드는 다른 연결", seen[-1][0] is not seen[0][0])
        client._transport._local.used_at -= tc.SESSION_IDLE_SEC + 1
        get(client)
        check("오래 쉰 연결은 새로 엶", seen[-1][0] is not seen[0][0])
        count = len(seen)
        for path in ("//evil.example/x", "@evil.example/", "/api/../x", "/api/v1/prices?x=1", "https://evil.example/api/", "/oauth2/token"):
            check(f"잘못된 경로 거부 {path}", raises(ValueError, lambda: client.request("GET", path, group="STOCK", priority=2)))
        check("모르는 그룹·우선순위 거부", raises(ValueError, lambda: get(client, group="NOPE")) and raises(ValueError, lambda: get(client, 9)))
        check("거부한 것은 보내지 않음", len(seen) == count)
    check("네트워크 예외는 TossError 이면서 requests 예외", issubclass(TossNetworkError, (TossError,)) and issubclass(TossNetworkError, requests.RequestException))
    code = "import sys; import core.trading.toss_client; print(sorted(m for m in ('pandas', 'core.vwap', 'config', 'dotenv') if m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], cwd=h.PROJECT_ROOT, capture_output=True, text=True, timeout=60)
    check("pandas 와 설정을 import 하지 않음", out.stdout.strip() == "[]", out.stdout + out.stderr)
    check("requests 로 밖에 나간 요청 0회", not REAL_HTTP, str(REAL_HTTP))


if __name__ == "__main__":
    sys.exit(h.finish([test_single_issue, test_401, test_outcomes, test_conflict, test_429, test_priority, test_configure, test_old_broker,
                       test_no_secrets, test_transport]))
