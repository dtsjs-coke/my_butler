"""토스 연결. 프로세스에 하나만 두고 토큰과 호출 한도를 함께 씁니다. 설계: docs/trading_design.md 8.1, docs/adr/0022

    client = get_toss_client()
    client.configure(client_id, client_secret, account_seq)     # 같은 값이면 아무 일도 하지 않음
    r = client.request("GET", "/api/v1/prices", group="MARKET_DATA", priority=2, params={"symbols": "AAA,BBB"})
    if r.outcome == "ok": r.data                                # 응답의 result 부분

- 토스는 클라이언트마다 토큰을 하나만 인정합니다. 새로 받으면 앞의 토큰은 바로 무효입니다. 그래서 발급은 여기서만 합니다.
- 응답을 못 받은 요청은 이 파일에서 다시 보내지 않습니다(주문이 두 번 들어갈 수 있음). 다시 보내는 것은 토스가
  처리하기 전에 거절한 것이 확실한 두 경우(토큰 문제 401 은 한 번, 429 는 기다림 상한까지)뿐입니다.
- 로그와 예외 문구에 토큰, 키, 계좌 번호, 응답 본문을 넣지 않습니다.
"""
import hashlib
import itertools
import logging
import math
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import requests

BASE_URL = "https://openapi.tossinvest.com"
TOKEN_PATH = "/oauth2/token"

# 우선순위. 숫자가 작을수록 먼저 보냅니다.
ORDER, LIVE, NORMAL, DOWNLOAD = 0, 1, 2, 3    # 실거래 주문·취소 / 실거래 시세·체결 확인 / 가상 시세와 화면 / 백테스트 내려받기
MAX_WAIT_SEC = {ORDER: 5.0, LIVE: 5.0, NORMAL: 20.0, DOWNLOAD: 60.0}

# 그룹별 초당 호출 수(공시 한도의 80%)
GROUP_RATES = {
    "AUTH": 4, "ACCOUNT": 0.8, "ASSET": 4, "STOCK": 4, "STOCK_ALL": 0.8, "MARKET_INFO": 2, "MARKET_DATA": 12,
    "MARKET_DATA_CHART": 16, "ORDER": 8, "ORDER_HISTORY": 4, "ORDER_INFO": 4, "CONDITIONAL_ORDER": 4,
    "CONDITIONAL_ORDER_HISTORY": 8,
}
ORDER_INFO_PEAK_RATE = 2           # 한국 시각 09:00~09:10
LIMIT_SHARE = 0.8                  # 응답 헤더가 알려 준 한도에서 쓰는 비율
MAX_BACKOFF_SEC = 30.0             # Retry-After 가 없을 때 두 배씩 늘리는 상한
MAX_RETRY_AFTER_SEC = 60.0         # Retry-After 가 이보다 길어도 이만큼 쉰 뒤 한 번 확인

TIMEOUT = (5, 10)                  # (연결, 응답)
TOKEN_TIMEOUT = (5, 5)             # 발급하는 동안 다른 스레드가 기다리므로 더 짧게
TOKEN_WAIT_SEC = 12.0              # 다른 스레드의 발급을 기다리는 상한
RENEW_BEFORE_SEC = 60.0
FAILURE_SHARE_SEC = 5.0            # 발급이 실패하면 우선순위 2·3 은 이 시간 동안 다시 시도하지 않음
CONFLICT_COUNT, CONFLICT_WINDOW_SEC = 3, 600.0      # 10분에 3번 밀려나면 다른 곳에서 같은 키를 쓰는 것
CONFLICT_PAUSE_SEC, CONFLICT_LIVE_INTERVAL_SEC = 600.0, 60.0
SESSION_IDLE_SEC = 20.0            # 이보다 오래 쉰 연결은 중간에서 끊겼을 수 있어 새로 엽니다

TOKEN_ERROR_CODES = ("invalid-token", "expired-token", "token-revoked")

logger = logging.getLogger("vwap_bot")   # trading_bot_common.log 에 남는 공용 로거


class TossError(Exception):
    """문구에 비밀값과 응답 본문이 없는 예외. sent=True 면 토스에 도착했을 수도 있습니다."""

    def __init__(self, message, status=0, code="", sent=False):
        super().__init__(message)
        self.status, self.code, self.sent = status, code, sent


class TossNetworkError(TossError, requests.exceptions.RequestException):
    """시간 초과, 연결 끊김, 읽을 수 없는 응답."""


@dataclass(frozen=True)
class TossResult:
    """outcome: "ok" | "rejected"(처리되지 않음이 확실) | "unknown"(처리됐는지 모름) | "unavailable"(토큰·한도 때문에 보내지 못함)
    data: 성공이면 응답의 result, 거부면 토스가 준 해결 힌트(error.data)"""
    outcome: str
    status: int = 0
    code: str = ""
    data: object = field(default=None, repr=False)
    message: str = ""


@dataclass(frozen=True)
class TossCredentials:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    account_seq: str = field(default="", repr=False)

    @property
    def key(self):
        return self.client_id, self.client_secret

    @property
    def mark(self) -> str:
        """어느 키와 계좌인지 견주는 표시. 키나 계좌를 되돌려 알아낼 수 없습니다."""
        return hashlib.sha256(f"{self.client_id}\0{self.account_seq}".encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Token:
    value: str = field(repr=False)
    expires_at: float
    renew_at: float


class _TokenBox:
    """키 하나의 토큰과 발급 기록. lock 을 쥔 스레드만 바꿉니다(읽기는 current 한 번이라 잠금이 필요 없음)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.current = None
        self.attempts = 0
        self.failure = None            # 마지막 발급이 실패했으면 (예외 종류, 문구, 상태, 코드)
        self.failed_at = -math.inf
        self.issued_at = -math.inf     # 마지막으로 발급을 시도한 때
        self.revoked = deque()
        self.conflict_until = -math.inf


class _Group:
    def __init__(self, rate):
        self.cond = threading.Condition()
        self.rate = rate
        self.sent = deque(maxlen=64)
        self.sent_low = deque(maxlen=64)
        self.waiters = []
        self.paused_until = -math.inf
        self.streak = 0
        self.seen_limit = None


class RateLimiter:
    """그룹마다 따로 줄을 세웁니다. 한 그룹이 쉬어도 다른 그룹은 그대로 나갑니다."""

    def __init__(self, rates=None):
        self._groups = {name: _Group(rate) for name, rate in (rates or GROUP_RATES).items()}
        self._seq = itertools.count()

    def has(self, name):
        return name in self._groups

    def acquire(self, name, priority, wait):
        """보낼 차례가 되면 기다린 시간(초), wait 안에 차례가 오지 않으면 None."""
        group = self._groups[name]
        me = (priority, next(self._seq))
        with group.cond:
            start = time.monotonic()
            deadline = start + wait
            group.waiters.append(me)
            try:
                while True:
                    now = time.monotonic()
                    first = min(group.waiters) == me
                    ready = self._ready_at(name, group, priority, now)
                    if first and ready <= now:
                        group.sent.append(now)
                        if priority >= DOWNLOAD:
                            group.sent_low.append(now)
                        return now - start
                    if now >= deadline or group.paused_until > deadline:
                        return None
                    until = min(ready, deadline) if first else deadline
                    group.cond.wait(max(until - now, 0.001))
            finally:
                group.waiters.remove(me)
                group.cond.notify_all()

    def _ready_at(self, name, group, priority, now):
        rate = self._rate(name, group)
        ready = max(now, group.paused_until, self._next_slot(group.sent, rate, now))
        if priority >= DOWNLOAD:
            ready = max(ready, self._next_slot(group.sent_low, rate / 2, now))
        return ready

    @staticmethod
    def _next_slot(sent, rate, now):
        """어느 구간을 잘라도 rate 를 넘지 않게 합니다. 초당 1번 미만이면 1번을 더 긴 간격으로."""
        count = max(1, int(rate))
        return sent[-count] + count / rate if len(sent) >= count else now

    @staticmethod
    def _rate(name, group):
        rate = group.rate
        if name == "ORDER_INFO":
            kst = time.gmtime(time.time() + 9 * 3600)
            if kst.tm_hour == 9 and kst.tm_min < 10:
                rate = min(rate, ORDER_INFO_PEAK_RATE)
        if group.seen_limit is not None:
            rate = min(rate, group.seen_limit * LIMIT_SHARE)
        return rate

    def feedback(self, name, status, headers):
        """응답을 보고 한도를 맞춥니다. 429 면 그룹 전체가 쉽니다."""
        limit = _positive(headers.get("X-RateLimit-Limit"))
        group = self._groups[name]
        with group.cond:
            if limit is not None:
                group.seen_limit = limit
            if status == 429:
                now = time.monotonic()
                delay = _positive(headers.get("Retry-After"))
                if now >= group.paused_until:      # 한꺼번에 받은 429 여러 개는 한 번으로 셈
                    delay = delay or min(MAX_BACKOFF_SEC, 2.0 ** min(group.streak, 10))
                    group.streak += 1
                if delay:
                    delay = min(delay, MAX_RETRY_AFTER_SEC)
                    group.paused_until = max(group.paused_until, now + delay + random.uniform(0, min(1.0, delay / 4)))
            elif 200 <= status < 300:
                group.streak = 0
            group.cond.notify_all()


class _SessionTransport:
    """스레드마다 requests.Session 하나. TLS 는 항상 검증하고 redirect 는 따라가지 않습니다."""

    def __init__(self):
        self._local = threading.local()

    def __call__(self, method, url, **kwargs):
        now = time.monotonic()
        session = getattr(self._local, "session", None)
        if session is None or now - self._local.used_at > SESSION_IDLE_SEC:
            if session is not None:
                session.close()
            session = self._local.session = requests.Session()
        try:
            return session.request(method, url, allow_redirects=False, verify=True, **kwargs)
        finally:
            self._local.used_at = time.monotonic()


class TossClient:
    """on_conflict: 토큰 다툼이 시작될 때 문구 하나를 받는 함수(없으면 로그만).
    주문을 내려던 스레드에서 불릴 수 있으므로 알림을 줄에 넣기만 하고 바로 끝나야 합니다."""

    def __init__(self, transport=None, rates=None):
        self._transport = transport or _SessionTransport()
        self._limiter = RateLimiter(rates)
        self._lock = threading.Lock()
        self._credentials = None
        self._boxes = {}
        self.on_conflict = None

    # ------------------------------------------------------------------ 키
    def configure(self, client_id, client_secret, account_seq) -> None:
        """request() 가 쓸 키를 정합니다. 키가 바뀌면 옛 토큰을 버립니다. 진행 중이던 옛 키의 발급 결과는 새 토큰에 닿지 않습니다."""
        new = TossCredentials(client_id, client_secret, str(account_seq or "")) if client_id and client_secret else None
        with self._lock:
            old = self._credentials
            if new == old:
                return
            if old is not None and (new is None or new.key != old.key):
                self._boxes.pop(old.key, None)
            self._credentials = new

    @property
    def configured(self) -> bool:
        return self._credentials is not None

    @property
    def mark(self) -> str:
        """지금 쓰는 키와 계좌의 표시(TossCredentials.mark). 키가 없으면 빈 글자."""
        credentials = self._credentials
        return credentials.mark if credentials else ""

    def is_account(self, seq) -> bool:
        """토스의 계좌 목록에서 본 순번이 지금 쓰는 계좌의 것인지."""
        credentials = self._credentials
        return credentials is not None and str(seq) == credentials.account_seq.strip()

    # ------------------------------------------------------------------ 요청
    def request(self, method, path, *, group: str, priority: int, params=None, body=None, account=False,
                timeout=TIMEOUT, only=None) -> TossResult:
        """only: 이 표시(mark)의 키일 때만 보냅니다. 확인해 둔 계좌가 아닌 곳으로 주문이 나가지 않게 합니다."""
        credentials = self._credentials
        if credentials is None:
            return TossResult("unavailable", code="not-configured", message="토스 키가 등록되지 않았습니다.")
        if only is not None and credentials.mark != only:
            return TossResult("unavailable", code="key-changed", message="토스 키가 바뀌어 보내지 않았습니다.")
        try:
            response = self.exchange(credentials, method, path, group=group, priority=priority, params=params, body=body,
                                     account=account, timeout=timeout, current_only=True)
        except TossError as e:
            return TossResult("unknown" if e.sent else "unavailable", e.status, e.code, None, str(e))
        return _to_result(response)

    def exchange(self, credentials, method, path, *, group, priority, params=None, body=None, account=False,
                 timeout=TIMEOUT, resend_429=True, current_only=False):
        """옛 TossBroker 가 쓰는 낮은 단계 호출. 응답을 그대로 돌려주고, 응답이 없으면 TossError 를 던집니다.
        current_only: 기다리는 사이 configure 로 키나 계좌가 바뀌었으면 보내지 않습니다."""
        if not path.startswith("/api/") or ".." in path or re.search(r"[?#\\\s]", path):
            raise ValueError("토스 API 경로가 올바르지 않습니다.")
        if priority not in MAX_WAIT_SEC or not self._limiter.has(group):
            raise ValueError("토스 호출의 그룹이나 우선순위가 올바르지 않습니다.")
        left = MAX_WAIT_SEC[priority]
        self._token(credentials, priority)        # 토큰을 기다리느라 이미 받은 차례를 묵히지 않게 먼저 확인
        response, renewed = None, False
        while True:
            waited = self._limiter.acquire(group, priority, max(left, 0.0))
            if waited is None:
                if response is not None:
                    return response               # 직전의 429 나 토큰 문제 401
                raise TossError("호출 한도 때문에 보내지 못했습니다.", code="rate-limit-wait")
            left -= waited
            token, _ = self._token(credentials, priority)
            if current_only and credentials != self._credentials:
                raise TossError("토스 키가 바뀌어 보내지 않았습니다.", code="key-changed")
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            if account:
                headers["X-Tossinvest-Account"] = credentials.account_seq
            response = self._send(method, path, group, headers=headers, params=params, json=body, timeout=timeout)
            if response.status_code == 429 and resend_429:
                continue
            if response.status_code == 401 and not renewed:
                code = _error(response)[0]
                if code in TOKEN_ERROR_CODES:
                    renewed = True
                    try:
                        self._token(credentials, priority, used=token, code=code)
                        continue
                    except TossError:
                        pass
            return response

    def _send(self, method, path, group, **kwargs):
        shown = re.sub(r"(orders/)[^/]+", r"\1*", path)
        started = time.monotonic()
        response = failure = None
        try:
            response = self._transport(method, BASE_URL + path, **{k: v for k, v in kwargs.items() if v is not None})
        except Exception as e:                    # 원래 예외에는 헤더나 본문이 들어 있을 수 있어 종류만 남김
            failure = type(e).__name__
        elapsed = time.monotonic() - started
        if failure:
            logger.info(f"[토스] {group} {method} {shown} 응답 없음({failure}) {elapsed:.2f}초")
            raise TossNetworkError(f"토스 응답을 받지 못했습니다 ({failure})", code="network", sent=True)
        status = response.status_code
        logger.log(logging.DEBUG if 200 <= status < 300 else logging.INFO,
                   f"[토스] {group} {method} {shown} HTTP {status} {elapsed:.2f}초")
        self._limiter.feedback(group, status, getattr(response, "headers", None) or {})
        return response

    # ------------------------------------------------------------------ 토큰
    def ensure_token(self, credentials, priority) -> bool:
        """쓸 수 있는 토큰을 준비합니다. 이번 호출이 새로 발급했으면 True, 준비하지 못하면 TossError."""
        return self._token(credentials, priority)[1]

    def peek_token(self, credentials):
        """지금 가진 (토큰, 만료 시각). 없으면 ("", 0.0)."""
        token = self._box(credentials).current
        return (token.value, token.expires_at) if token else ("", 0.0)

    def adopt_token(self, credentials, value, expires_at) -> None:
        """밖에서 받은 토큰을 넣습니다(옛 TossBroker 의 access_token 대입을 받아 주는 용도)."""
        box = self._box(credentials)
        with box.lock:
            box.current = _Token(value, expires_at, expires_at - RENEW_BEFORE_SEC) if value else None

    def _box(self, credentials):
        with self._lock:
            return self._boxes.setdefault(credentials.key, _TokenBox())

    def _token(self, credentials, priority, used=None, code=""):
        """(토큰, 이번에 발급했는지). used: 방금 401 을 받은 토큰. 그것이 아직 현재 토큰일 때만 버리고 새로 받습니다."""
        box = self._box(credentials)

        def usable():
            token = box.current
            return token.value if token and token.value != used and time.time() < token.renew_at else None

        value = usable()
        if value:
            return value, False
        attempts = box.attempts
        if not box.lock.acquire(timeout=TOKEN_WAIT_SEC):
            raise TossError("토큰 발급을 기다리다 시간이 지났습니다.", code="token-wait")
        conflict = False
        try:
            if used is not None and box.current and box.current.value == used:
                box.current = None
                conflict = code == "token-revoked" and self._count_revoked(box)
            value = usable()
            if value:
                return value, False
            now = time.monotonic()
            waited_failure = box.attempts != attempts                      # 기다리는 동안 끝난 발급의 결과를 함께 씀
            recent_failure = priority >= NORMAL and now - box.failed_at < FAILURE_SHARE_SEC
            if box.failure and (waited_failure or recent_failure):
                self._raise_failure(box)
            if now < box.conflict_until and (priority >= NORMAL or now - box.issued_at < CONFLICT_LIVE_INTERVAL_SEC):
                raise TossError("다른 곳에서 같은 토스 키를 쓰고 있어 토큰 발급을 잠시 멈췄습니다.", code="token-conflict")
            return self._issue(box, credentials, priority), True
        finally:
            box.lock.release()
            if conflict:
                self._alert_conflict()

    def _issue(self, box, credentials, priority):
        """box.lock 을 쥔 채 부릅니다. 잠금을 쥐고 네트워크를 쓰는 곳은 여기뿐입니다."""
        if self._limiter.acquire("AUTH", priority, MAX_WAIT_SEC[ORDER]) is None:
            raise TossError("토큰 발급 한도 때문에 잠시 기다려야 합니다.", code="rate-limit-wait")
        box.issued_at = time.monotonic()
        kind, status, code, value, ttl = TossError, 0, "", "", None
        try:
            response = self._send("POST", TOKEN_PATH, "AUTH", timeout=TOKEN_TIMEOUT,
                                  headers={"Content-Type": "application/x-www-form-urlencoded"},
                                  data={"grant_type": "client_credentials", "client_id": credentials.client_id,
                                        "client_secret": credentials.client_secret})
            status = response.status_code
            if status == 200:
                body = _json(response)
                value, ttl = body.get("access_token"), _positive(body.get("expires_in", 3600))
            else:
                code = _error(response)[0]
        except TossNetworkError as e:
            kind, code = TossNetworkError, str(e.code)
        box.attempts += 1
        if isinstance(value, str) and value and ttl:
            now = time.time()
            box.current = _Token(value, now + ttl, now + ttl - min(RENEW_BEFORE_SEC, ttl / 2))
            box.failure, box.failed_at = None, -math.inf
            logger.info("[토스] 토큰을 새로 받았습니다.")
            return value
        if status == 200:
            kind, code = TossNetworkError, "bad-response"
        detail = ", ".join(part for part in (f"HTTP {status}" if status else "", code) if part)
        box.current = None
        box.failure, box.failed_at = (kind, f"토큰 발급 실패 ({detail})", status, code), time.monotonic()
        self._raise_failure(box)

    @staticmethod
    def _raise_failure(box):
        kind, message, status, code = box.failure
        raise kind(message, status, code)

    @staticmethod
    def _count_revoked(box):
        """토큰이 다른 발급에 밀려난 횟수를 셉니다. 다툼이 새로 시작됐으면 True."""
        now = time.monotonic()
        box.revoked.append(now)
        while now - box.revoked[0] > CONFLICT_WINDOW_SEC:
            box.revoked.popleft()
        if now < box.conflict_until or len(box.revoked) < CONFLICT_COUNT:
            return False
        box.conflict_until = now + CONFLICT_PAUSE_SEC
        return True

    def _alert_conflict(self):
        text = ("TOKEN_CONFLICT 다른 곳에서 같은 토스 키를 쓰고 있습니다. 10분 동안 토큰 발급을 멈춥니다"
                "(실거래는 1분에 한 번까지). 다른 기기나 PC 에서 켜 둔 서버를 꺼 주세요.")
        logger.critical(f"[토스] {text}")
        if self.on_conflict:
            try:
                self.on_conflict(text)
            except Exception as e:
                logger.warning(f"[토스] 토큰 다툼 알림 실패({type(e).__name__})")


# ---------------------------------------------------------------------- 응답 읽기
def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and math.isfinite(number) else None


def _json(response):
    """JSON 객체. 읽을 수 없으면 빈 dict."""
    try:
        body = response.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _error(response):
    """(오류 코드, 해결 힌트). 코드는 정해진 모양일 때만 씁니다(본문이 로그로 새지 않게)."""
    error = _json(response).get("error")
    code, data = (error.get("code"), error.get("data")) if isinstance(error, dict) else (error, None)
    return (code if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z_-]{0,59}", code) else ""), data


def error_code(response) -> str:
    return _error(response)[0]


def _to_result(response):
    status = response.status_code
    if 200 <= status < 300:
        body = _json(response)
        if status == 204 or "result" in body:
            return TossResult("ok", status, "", body.get("result"), "")
        return TossResult("unknown", status, "bad-response", None, f"토스 응답을 읽지 못했습니다 (HTTP {status})")
    code, data = _error(response)
    detail = f"HTTP {status}" + (f", {code}" if code else "")
    if status == 429 or (status == 401 and code in TOKEN_ERROR_CODES):
        return TossResult("unavailable", status, code, None, f"토큰이나 호출 한도 때문에 처리되지 않았습니다 ({detail})")
    if status < 400 or status >= 500 or status == 408 or code == "request-in-progress":
        return TossResult("unknown", status, code, None, f"처리됐는지 알 수 없는 응답입니다 ({detail})")
    return TossResult("rejected", status, code, data, f"토스가 요청을 받아들이지 않았습니다 ({detail})")


_client = TossClient()


def get_toss_client() -> TossClient:
    return _client
