"""
새 주식 API(/vwap/api/trading)의 공통 부분·백테스트 경로·토스 키 넣기 검증. 설계 12.2~12.4장, 13장.

Flask test_client 만 씁니다. 시세와 기법 시험 작업은 가짜로 바꾸고 네트워크를 막으며, 데이터는 임시 폴더를 씁니다.

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_api.py
"""
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import date, timedelta
from unittest import mock

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPTS_DIR)
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, SCRIPTS_DIR)
REAL_DATA_DIR = os.path.join(PROJECT_ROOT, "data")


def _hash_tree(path):
    out = {}
    for root, _d, files in os.walk(path):
        for name in sorted(files):
            with open(os.path.join(root, name), "rb") as f:
                out[os.path.relpath(os.path.join(root, name), path)] = hashlib.sha256(f.read()).hexdigest()
    return out


DATA_BEFORE = _hash_tree(REAL_DATA_DIR)

NET_ATTEMPTS = []


def _blocked(*a, **kw):
    NET_ATTEMPTS.append("blocked")
    raise RuntimeError("테스트: 네트워크 금지")


import requests  # noqa: E402

requests.sessions.Session.request = _blocked
socket.socket.connect = _blocked

import test_vwap_reliability as h  # noqa: E402  (설정·거래 DATA_DIR 을 임시 폴더로, Discord 전송 끄기)
import core.vwap.config_manager as cm  # noqa: E402

cm.load_dotenv = lambda *a, **k: False
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False                 # flask_app 이 로컬 .env 를 올리지 않게
for _k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_ACCOUNT_SEQ", "VWAP_ADMIN_PASSWORD"):
    os.environ.pop(_k, None)
TOKEN = "test-" + os.urandom(12).hex()
os.environ["BUTLER_API_TOKEN"] = TOKEN

from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

PASSWORD = "test-pass-" + os.urandom(6).hex()
KEY_ID, KEY_SECRET, KEY_SEQ = "keyid-first-111", "keysecret-first-222", "99887766"
NEW_SECRET = "keysecret-second-333"

LOGS = []


class _Capture(logging.Handler):
    def emit(self, record):
        LOGS.append(self.format(record))


logging.getLogger().addHandler(_Capture())
logging.getLogger("vwap_bot").addHandler(_Capture())

TEMP = tempfile.mkdtemp(prefix="trading_api_test_")


def write_config(**values):
    config = VwapConfigManager.get_default_config()
    config["admin_password_hash"] = VwapCrypto.hash_password(PASSWORD)
    config.update(values)
    VwapConfigManager.save_config(config)


write_config(toss_client_id=KEY_ID, toss_client_secret=KEY_SECRET, toss_account_seq=KEY_SEQ)

from core.trading.lab import job, results  # noqa: E402

job._manager = job.JobManager(folder=os.path.join(TEMP, "jobs"))
results._store.folder = os.path.join(TEMP, "results")
REAL_MANAGER = job._manager

# 가상 계좌 도구(시계, 지어낸 시세, 저장소+실행기 한 벌)는 실행기 시험의 것을 씁니다
import test_trading_paper as paper  # noqa: E402
from core.trading import status, storage  # noqa: E402
from core.trading.accounts import AccountStore  # noqa: E402
from core.trading.paper_runner import PaperHub  # noqa: E402

# 화면과 홈 요약이 운영 data/ 의 계좌를 읽지 않도록 임시 실행기를 둡니다
BOOT_ROOT = os.path.join(TEMP, "boot_accounts")
status._hub = PaperHub(AccountStore(BOOT_ROOT), paper.FakeData(paper.Clock(), [], {}, {}), None)

import api.flask_app as fa  # noqa: E402
from api import trading_accounts, trading_api, vwap_api  # noqa: E402
from core.trading import market_time as mt  # noqa: E402
from core.trading.market_data import HistoryError  # noqa: E402
from core.trading.models import Bars, day_number  # noqa: E402
from core.trading.toss_client import get_toss_client  # noqa: E402

CONFIGURED_AT_START = get_toss_client().configured
BASE = "/vwap/api/trading"

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not cond else ""))


# ---------------------------------------------------------------- 가짜 시세·작업
def weekdays(count, start="2026-01-05"):
    out, day = [], date.fromisoformat(start)
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


DATES = weekdays(60)


def make_bars(dates, base=100.0):
    closes = [base * (1 + 0.08 * ((i % 10) - 5) / 5) for i in range(len(dates))]
    opens = [closes[0], *closes[:-1]]
    return Bars(np.array([mt.rule_day("US", d).open_ts for d in dates], dtype=np.int64), np.array(opens),
                np.array([max(o, c) * 1.01 for o, c in zip(opens, closes)]),
                np.array([min(o, c) * 0.99 for o, c in zip(opens, closes)]), np.array(closes),
                np.full(len(dates), 1e6), np.array([day_number(d) for d in dates], dtype=np.int32), "yahoo")


class Ref:
    def __init__(self, bars, notes):
        self._bars, self.notes = bars, notes

    def bars(self):
        return self._bars


class FakeData:
    def __init__(self):
        self.calls, self.bars, self.fail, self.payout, self.listing = [], make_bars(DATES), set(), [], True
        self.notes = ["시세 출처: Yahoo", "전에 받아 둔 시세를 썼습니다."]

    def history(self, market, symbol, bar, start, end, progress=None):
        self.calls.append(("history", symbol, bar))
        if symbol in self.fail:
            raise HistoryError(symbol, "시세를 주는 곳에 연결하지 못했습니다.")
        return Ref(self.bars, list(self.notes) + [self.notes[0]])

    def dividends(self, market, symbol, start, end):
        if self.payout is None:
            raise HistoryError(symbol, "배당 자료를 받지 못했습니다.")
        return self.payout

    def fx_daily(self, start, end):
        return {d: 1400.0 for d in DATES}

    def search_symbols(self, market, query, limit=20):
        if not self.listing:
            return None
        return [{"symbol": "AAA", "name": "예시전자", "type": "STOCK"}] if query == "AAA" else []


import numpy as np  # noqa: E402

FAKE = FakeData()
trading_api.get_market_data = lambda: FAKE


class FakeJobs:
    def __init__(self):
        self.started, self.busy, self.jobs = [], None, {}

    def start(self, config, cash, start, end):
        if self.busy:
            raise job.Busy(self.busy)
        self.started.append((config, cash, start, end))
        return "j_" + "a" * 12

    def status(self, job_id):
        return self.jobs.get(job_id)

    def cancel(self, job_id):
        return job_id in self.jobs and self.jobs[job_id]["state"] == "running"

    def recover(self):
        return 0


# ---------------------------------------------------------------- 요청 도우미
ORIGIN = {"Origin": "http://localhost"}


def anon():
    return fa.app.test_client()


def admin():
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return client


def post(path, body, client=None, headers=ORIGIN, content_type="application/json", raw=None):
    data = raw if raw is not None else json.dumps(body)
    return (client or admin()).post(BASE + path, data=data, headers=headers, content_type=content_type)


def get(path, client=None):
    return (client or admin()).get(BASE + path)


def error(response):
    return (response.get_json() or {}).get("error") or {}


def paths(response):
    return [f["path"] for f in error(response).get("fields", [])]


def code(response):
    return response.status_code, error(response).get("code")


DCA = {"items": [{"market": "US", "symbol": "AAA", "weight": 50}, {"market": "US", "symbol": "BBB", "weight": 50}],
       "start": DATES[0], "end": DATES[-1], "currency": "USD", "amount": 1000, "schedule": "weekly", "weekday": 0}
SWING = {"market": "US", "symbol": "AAA", "start": DATES[0], "end": DATES[-1], "amount": 10000}
GRID = {**SWING, "ups": [3, 5], "downs": [3, 5]}
MANUAL = {**SWING, "actions": [{"date": DATES[1], "side": "BUY", "price": None, "ratio_pct": 100},
                              {"date": DATES[8], "side": "SELL", "price": None, "ratio_pct": 50}]}
CALCS = (("/lab/dca", DCA, "dca"), ("/lab/swing", SWING, "swing"), ("/lab/swing/grid", GRID, "grid"),
         ("/lab/manual", MANUAL, "manual"))


# ---------------------------------------------------------------- 시험
def trading_rules():
    return [r for r in fa.app.url_map.iter_rules() if r.rule.startswith(BASE)]


def test_auth():
    """모든 경로가 관리자 세션 쿠키만 받음"""
    rules = trading_rules()
    check("등록된 경로를 찾음", len(rules) >= 15 and all(r.endpoint.startswith("trading_api.") for r in rules),
          str(len(rules)))
    token = VwapCrypto.generate_session_token("admin")
    real_now = time.time()
    with mock.patch("core.vwap.crypto.time.time", lambda: real_now - 90_000):
        old = VwapCrypto.generate_session_token("admin")
    expired = fa.app.test_client()
    expired.set_cookie("vwap_session", old)
    cases = (("비로그인", anon(), {}), ("만료된 세션", expired, {}), ("API 토큰만", anon(), {"X-Butler-Token": TOKEN}),
             ("Bearer 헤더만", anon(), {"Authorization": "Bearer " + token}))
    for label, client, extra in cases:
        wrong = []
        for rule in rules:
            url = rule.rule
            for name in rule.arguments:
                url = url.replace(f"<{name}>", "x")
            for method in rule.methods - {"HEAD"}:
                r = client.open(url, method=method, headers={**ORIGIN, **extra}, json={})
                if code(r) != (401, "LOGIN_REQUIRED"):
                    wrong.append((method, url, r.status_code))
        check(f"{label} → 전부 401", not wrong, str(wrong))


def test_origin():
    """상태를 바꾸는 요청의 출처"""
    def status(headers):
        return post("/lab/results/r_000000000000/delete", {}, headers=headers).status_code

    for value, want in (("same-origin", 404), ("same-site", 403), ("cross-site", 403), ("none", 403)):
        got = status({"Sec-Fetch-Site": value, "Origin": "http://localhost"})
        check(f"Sec-Fetch-Site: {value}", got == want, str(got))
    check("Sec-Fetch-Site 가 있으면 Origin 은 보지 않음",
          status({"Sec-Fetch-Site": "same-origin", "Origin": "http://other.example"}) == 404)
    for value, want in (("http://localhost", 404), ("https://localhost", 404), ("HTTP://LOCALHOST", 404),
                        ("null", 403), ("", 403), ("http://localhost:81", 403), ("http://localhost.other.example", 403),
                        ("http://local", 403), ("http://a@localhost", 403), ("localhost", 403),
                        ("http://localhost/x", 403)):
        got = status({"Origin": value})
        check(f"Origin {value!r}", got == want, str(got))
    check("헤더가 둘 다 없음", status({}) == 403)
    check("X-Forwarded-Host 는 믿지 않음",
          status({"Origin": "http://other.example", "X-Forwarded-Host": "other.example"}) == 403)
    check("GET 은 출처를 보지 않음", admin().get(BASE + "/catalog").status_code == 200)
    r = post("/lab/swing", SWING, headers={})
    check("거부 응답 모양", code(r) == (403, "BAD_ORIGIN") and r.get_json()["ok"] is False)


def test_body():
    """형식·크기·값"""
    check("text/plain → 415", post("/lab/swing", SWING, content_type="text/plain").status_code == 415)
    check("폼 → 415", post("/lab/swing", SWING, content_type="application/x-www-form-urlencoded").status_code == 415)
    r = post("/lab/swing", None, raw='{"symbol":"' + "A" * 70_000 + '"}')
    check("64KB 초과 → 413", code(r) == (413, "TOO_LARGE"), str(r.status_code))
    for label, raw in (("배열", "[1]"), ("문자열", '"x"'), ("null", "null"), ("깨진 JSON", "{"),
                       ("NaN", '{"amount":NaN}'), ("1e999", '{"amount":1e999}'),
                       ("아주 큰 정수", '{"amount":1' + "0" * 400 + "}"), ("깊은 중첩", "[" * 50_000)):
        for path, _b, _k in CALCS:
            r = post(path, None, raw=raw)
            if code(r) != (422, "INVALID"):
                check(f"본문 {label} {path}", False, f"{r.status_code}")
                break
        else:
            check(f"본문 {label} → 422", True)
    FAKE.calls.clear()
    bad = (("모르는 칸", "/lab/swing", {**SWING, "result": 1}, "result"),
           ("음수 금액", "/lab/swing", {**SWING, "amount": -1}, "amount"),
           ("NaN 글자", "/lab/swing", {**SWING, "amount": "NaN"}, "amount"),
           ("큰 금액", "/lab/swing", {**SWING, "amount": 1e15}, "amount"),
           ("종목 형식", "/lab/swing", {**SWING, "symbol": "../x"}, "symbol"),
           ("시장", "/lab/swing", {**SWING, "market": ["US"]}, "market"),
           ("비용 칸", "/lab/swing", {**SWING, "cost": {"x": 1}}, "cost.x"),
           ("비용 값", "/lab/swing", {**SWING, "cost": {"fee_buy_pct": "1"}}, "cost.fee_buy_pct"),
           ("아주 옛날", "/lab/swing", {**SWING, "start": "0001-01-01", "end": "0002-01-01"}, "start"),
           ("날짜 모양", "/lab/swing", {**SWING, "start": 5}, "start"),
           ("빠진 칸", "/lab/swing", {"market": "US"}, "symbol"),
           ("5분봉 긴 기간", "/lab/swing", {**SWING, "bar": "5m", "start": "2025-01-05"}, "start"),
           ("간격표 값", "/lab/swing/grid", {**GRID, "ups": [1000]}, "ups.0"),
           ("직접 찍기 모양", "/lab/manual", {**MANUAL, "actions": "x"}, "actions"),
           ("정기 매수 비율", "/lab/dca", {**DCA, "items": [{"market": "US", "symbol": "AAA", "weight": 10}]}, "items"),
           ("정기 매수 종목 칸", "/lab/dca", {**DCA, "items": [{"symbol": "AAA"}]}, "items.0.market"))
    for label, path, body, field in bad:
        r = post(path, body)
        check(f"{label} → 422 {field}", code(r) == (422, "INVALID") and field in paths(r),
              f"{r.status_code} {paths(r)}")
    check("틀린 입력은 시세를 받지 않음", not FAKE.calls, str(FAKE.calls))


def test_calculations():
    """계산 네 가지: 결과, 안내, 배당, 오류, 동시 1개"""
    for path, body, kind in CALCS:
        r = post(path, body)
        data = (r.get_json() or {}).get("data") or {}
        check(f"{path} 200", r.status_code == 200 and data.get("kind") == kind and data["source"].startswith("c_"),
              f"{r.status_code} {r.get_json()}")
        notes = data.get("notes", [])
        check(f"{path} 시세 안내를 한 번씩", all(sum(n.startswith(x) for n in notes) == 1 for x in FAKE.notes)
              and len(notes) == len(set(notes)), str(notes))
        check(f"{path} 배당이 없으면 안내 없음", not any("배당 자료" in n for n in notes), str(notes))
        check(f"{path} no-store", r.headers["Cache-Control"] == "no-store")
        FAKE.payout = None
        r = post(path, body)
        check(f"{path} 배당을 못 받아도 계산하고 알림",
              r.status_code == 200 and any("배당 자료" in n for n in r.get_json()["data"]["notes"]), str(r.status_code))
        FAKE.payout = []
    won = {**DCA, "currency": "KRW", "amount": 1_000_000}
    check("원화 정기 매수", post("/lab/dca", won).status_code == 200)
    sold = [post("/lab/dca", {**won, **fee}).get_json()["data"] for fee in ({}, {"fee_buy_pct": 0, "fee_sell_pct": 0})]
    check("적지 않은 수수료는 시장 기본값, 0 을 적으면 0", sold[0]["fees"] > 0 and sold[0]["value_if_sold"] < sold[0]["value"]
          and sold[1]["fees"] == 0 and sold[1]["value_if_sold"] == sold[1]["value"], str((sold[0]["fees"], sold[1]["fees"])))
    FAKE.fail = {"BBB"}
    r = post("/lab/dca", DCA)
    check("시세를 못 받으면 503 과 종목", code(r) == (503, "DATA_UNAVAILABLE") and error(r)["symbol"] == "BBB", str(r.get_json()))
    FAKE.fail = set()
    with trading_api._calc_lock:
        for path, body, _kind in CALCS:
            check(f"{path} 계산 중이면 429", code(post(path, body)) == (429, "BUSY"))
    check("끝나면 잠금이 풀림", post("/lab/swing", SWING).status_code == 200)
    with mock.patch.object(trading_api.swing, "run_swing", side_effect=RuntimeError("C:/secret/path")):
        r = post("/lab/swing", SWING)
    text = r.get_data(as_text=True)
    check("내부 오류는 일반 문구", code(r) == (500, "SERVER_ERROR") and "secret" not in text and "RuntimeError" not in text, text)
    check("오류 뒤에도 잠금이 풀림", post("/lab/swing", SWING).status_code == 200)


def test_results():
    """결과 저장: 서버가 기억한 것만"""
    source = post("/lab/swing", SWING).get_json()["data"]["source"]
    body = {"kind": "swing", "name": " <b>내 결과</b> ", "source": source}
    r = post("/lab/results", body)
    check("저장 201", r.status_code == 201, str(r.get_json()))
    rid = r.get_json()["data"]["id"]
    r = get(f"/lab/results/{rid}")
    record = r.get_json()["data"]
    check("이름은 글자 그대로, JSON 응답", record["name"] == "<b>내 결과</b>" and r.mimetype == "application/json")
    check("입력과 결과를 저장", record["input"] == SWING and record["output"]["kind"] == "swing")
    check("목록", [x["id"] for x in get("/lab/results").get_json()["data"]["items"]] == [rid])
    check("화면이 보낸 결과는 거부", code(post("/lab/results", {**body, "output": {"final_value": 1}})) == (422, "INVALID"))
    check("모르는 번호 404", post("/lab/results", {**body, "source": "c_000000000000"}).status_code == 404)
    check("글자가 아닌 번호 404", post("/lab/results", {**body, "source": {"a": 1}}).status_code == 404)
    check("종류가 다르면 422", paths(post("/lab/results", {**body, "kind": "dca"})) == ["kind"])
    for label, name in (("제어문자", "a\nb"), ("빈 이름", " "), ("긴 이름", "가" * 31), ("숫자", 3)):
        check(f"저장 이름 {label}", paths(post("/lab/results", {**body, "name": name})) == ["name"])
        check(f"이름 바꾸기 {label}", paths(post(f"/lab/results/{rid}/rename", {"name": name})) == ["name"])
    check("이름 바꾸기", post(f"/lab/results/{rid}/rename", {"name": "새 이름"}).status_code == 200
          and get(f"/lab/results/{rid}").get_json()["data"]["name"] == "새 이름")
    missing = get("/lab/results/r_000000000000")
    for bad in ("abc", "r_XYZ", "r_000000000000.json", "..%5Cx"):
        r = get(f"/lab/results/{bad}")
        check(f"형식이 틀린 번호 {bad} = 없는 번호", (r.status_code, r.get_json()) == (404, missing.get_json()))
    with open(os.path.join(results._store.folder, "r_" + "b" * 12 + ".json"), "w", encoding="utf-8") as f:
        f.write("{깨짐")
    r = get("/lab/results/r_" + "b" * 12)
    text = json.dumps(r.get_json(), ensure_ascii=False)
    check("깨진 파일: 경로·파일 이름 없이", r.status_code == 422 and ".json" not in text and "corrupt" not in text, text)
    check("삭제", post(f"/lab/results/{rid}/delete", {}).status_code == 200
          and post(f"/lab/results/{rid}/delete", {}).status_code == 404)

    sources = [post("/lab/swing", SWING).get_json()["data"]["source"] for _ in range(21)]
    check("최근 20개만", post("/lab/results", {**body, "source": sources[0]}).status_code == 404
          and post("/lab/results", {**body, "source": sources[1]}).status_code == 201)
    with mock.patch.object(trading_api, "_clock", lambda: time.monotonic() + 3601):
        check("1시간이 지나면 없음", post("/lab/results", {**body, "source": sources[-1]}).status_code == 404)


def test_method():
    """기법 시험 작업"""
    config = {**trading_api.config_schema.default_config("paper", "US"), "id": "real",
              "symbols": [{"symbol": "AAA", "name": "예시"}]}
    config["methods"]["vwap_reversion"]["on"] = True
    body = {"config": config, "cash": 10_000, "start": DATES[0], "end": DATES[10]}
    bad = post("/lab/method", {**body, "cash": -5})
    check("실제 작업 관리의 입력 검사 → 422", code(bad) == (422, "INVALID") and "cash" in paths(bad), str(bad.get_json()))
    fake = FakeJobs()
    job._manager = fake
    try:
        r = post("/lab/method", body)
        check("202 job_id", r.status_code == 202 and r.get_json()["data"]["job_id"] == "j_" + "a" * 12, str(r.get_json()))
        sent = fake.started[-1][0]
        check("id 는 서버가, 빈 이름은 '기법 시험'",
              sent["id"].startswith("p_") and len(sent["id"]) == 10 and sent["name"] == "기법 시험", str(sent["id"]))
        check("real 거부", paths(post("/lab/method", {**body, "config": {**config, "kind": "real"}})) == ["config.kind"])
        check("설정이 객체가 아니면 422", paths(post("/lab/method", {**body, "config": []})) == ["config"])
        fake.busy = "j_" + "c" * 12
        r = post("/lab/method", body)
        check("이미 도는 작업 409", code(r) == (409, "BUSY") and error(r)["job_id"] == fake.busy, str(r.get_json()))
        running, done, failed = "j_" + "1" * 12, "j_" + "2" * 12, "j_" + "3" * 12
        fake.jobs = {running: {"job_id": running, "state": "running", "pct": 50, "message": "계산하는 중입니다."},
                     done: {"job_id": done, "state": "done", "pct": 100, "message": "끝", "input": body,
                            "result": {"kind": "method", "headline": "h", "notes": []}},
                     failed: {"job_id": failed, "state": "failed", "pct": 40,
                              "message": job.BROKEN_TEXT + "(ValueError)."}}
        check("진행 상태", get(f"/lab/jobs/{running}").get_json()["data"]["pct"] == 50)
        check("실패 문구에 예외 이름 없음",
              "ValueError" not in get(f"/lab/jobs/{failed}").get_data(as_text=True))
        check("취소", post(f"/lab/jobs/{running}/cancel", {}).status_code == 200)
        check("끝난 작업 취소 404", post(f"/lab/jobs/{done}/cancel", {}).status_code == 404)
        save = {"kind": "method", "name": "기법", "source": done}
        check("끝난 작업의 결과 저장", post("/lab/results", save).status_code == 201)
        check("도는 작업은 저장 못 함", post("/lab/results", {**save, "source": running}).status_code == 404)
    finally:
        job._manager = REAL_MANAGER
    a, b = get("/lab/jobs/j_000000000000"), get("/lab/jobs/abc")
    check("없는 작업과 틀린 번호가 같음", (a.status_code, a.get_json()) == (404, b.get_json()) and b.status_code == 404)


def test_lookup():
    """목록·검색·일봉·화면"""
    data = get("/catalog").get_json()["data"]
    check("목록", len(data["methods"]) == len(trading_api.METHODS) and data["presets"] and data["filters"]
          and data["guards"] and "확인되지 않았습니다" in data["notice"])
    check("시장별 기본값", all(set(p["default"]) == {"US", "KR"} for m in data["methods"] for p in m["params"]))
    check("모르는 조회 칸 거부", code(get("/catalog?x=1")) == (422, "INVALID"))
    check("검색", get("/symbols?market=US&q=AAA").get_json()["data"][0]["symbol"] == "AAA")
    check("검색 결과 없음", get("/symbols?market=US&q=ZZ").get_json()["data"] == [])
    FAKE.listing = False
    check("목록을 못 받으면 503", code(get("/symbols?market=US&q=ZZ")) == (503, "DATA_UNAVAILABLE"))
    FAKE.listing = True
    check("검색어 길이", paths(get("/symbols?market=US&q=" + "a" * 21)) == ["q"])
    check("시장", paths(get("/symbols?market=JP&q=a")) == ["market"])
    query = f"/lab/bars?market=US&symbol=AAA&start={DATES[0]}&end={DATES[-1]}"
    r = get(query)
    data = r.get_json()["data"]
    check("일봉", len(data["bars"]) == len(DATES) and data["bars"][0][0] == DATES[0] and data["notes"]
          and r.headers["Cache-Control"] == "no-store", str(r.status_code))
    with mock.patch.object(trading_api, "MAX_PREVIEW_BARS", 10):
        data = get(query).get_json()["data"]
    check("일봉 상한", len(data["bars"]) == 10 and data["truncated"] and data["bars"][-1][0] == DATES[-1])
    check("일봉 종목 형식", paths(get(query.replace("AAA", "a*"))) == ["symbol"])

    r = anon().get("/vwap/lab")
    check("화면: 비로그인은 로그인으로", r.status_code == 302 and r.headers["Location"].endswith("/vwap/?next=/vwap/lab"),
          str(r.headers.get("Location")))
    page = admin().get("/vwap/lab")
    check("화면: 로그인하면 200", page.status_code == 200)
    html = page.get_data(as_text=True)
    used = [s for s in re.findall(r'(?:src|href)="(/static/(?:trading|vendor)/[^"]+)"', html)]
    missing = [s for s in used if not os.path.isfile(os.path.join(PROJECT_ROOT, "api", *s.lstrip("/").split("/")))]
    check("화면: 쓰는 파일이 모두 있음", not missing and all(
        any(s.endswith("/" + name) for s in used)
        for name in ("trading.css", "chart-theme.js", "common.js", "charts.js", "lab.js", "lab-dca.js", "lab-swing.js")),
        str(missing))
    body = html.split('<div class="tr-root">', 1)[1].split('<!-- [MODAL]', 1)[0]
    check("화면: 본문에 인라인 이벤트 속성 없음", not re.findall(r"<[^>]*\son[a-z]+\s*=", body))


def test_toss_keys():
    """토스 키 넣기"""
    client = get_toss_client()
    check("서버 시작 뒤 configured", CONFIGURED_AT_START)
    r = admin().post("/vwap/api/config", json={"toss_client_secret": NEW_SECRET, "current_password": PASSWORD})
    check("키 저장 200", r.status_code == 200, str(r.get_json()))
    check("새 키로 바뀜", client.configured and client._credentials.client_secret == NEW_SECRET)
    write_config()
    vwap_api.prepare_trading()
    check("키가 없으면 거짓", not client.configured)
    with open(cm.CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write("{깨짐")
    vwap_api.prepare_trading()
    check("설정 파일이 깨져도 예외 없음", not client.configured)
    with mock.patch.object(VwapConfigManager, "load_config", side_effect=OSError("x")), \
            mock.patch.object(REAL_MANAGER, "recover") as recover:
        vwap_api.prepare_trading()
    check("키를 못 넣어도 작업 정리는 함", recover.call_count == 1)

    boot = ("import sys, requests\n"
            "requests.sessions.Session.request = None\n"
            f"sys.path[:0] = [{PROJECT_ROOT!r}, {SCRIPTS_DIR!r}]\n"
            "import dotenv; dotenv.load_dotenv = lambda *a, **k: False\n"
            "import core.vwap.config_manager as cm\n"
            "cm.load_dotenv = lambda *a, **k: False\n"
            f"cm.DATA_DIR, cm.CONFIG_PATH = {TEMP!r}, {os.path.join(TEMP, 'broken.json')!r}\n"
            "open(cm.CONFIG_PATH, 'w').write('{')\n"
            "from core.trading.lab import job\n"
            f"job._manager = job.JobManager(folder={os.path.join(TEMP, 'boot_jobs')!r})\n"
            "from core.trading import status, accounts, paper_runner\n"
            f"status._hub = paper_runner.PaperHub(accounts.AccountStore({os.path.join(TEMP, 'boot2')!r}), object(), None)\n"
            "status.start_all = lambda: print('STARTED')\n"
            "import api.flask_app as fa\n"
            "print('BOOTED', 'trading_api.catalog' in fa.app.view_functions)\n"
            "from api.vwap_api import start_accounts\n"
            "start_accounts()\n")
    done = subprocess.run([sys.executable, "-X", "utf8", "-c", boot], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120)
    check("설정 파일이 깨져 있어도 서버가 뜸", "BOOTED True" in done.stdout, done.stderr[-1500:])
    check("불러오는 것만으로는 가상 계좌가 켜지지 않음", 0 <= done.stdout.find("BOOTED") < done.stdout.find("STARTED"), done.stdout[-300:])
    with open(os.path.join(PROJECT_ROOT, "butler_pro.py"), encoding="utf-8") as f:
        before, _, main = f.read().partition('if __name__ == "__main__":')
    check("서버로 뜰 때 켬", main.count("start_accounts()") == 1 and "start_accounts()" not in before)
    with mock.patch.object(status, "start_all", side_effect=OSError("연습")):
        vwap_api.start_accounts()
    check("가상 계좌를 켜지 못해도 서버는 계속 뜸", True)

    joined = "\n".join(LOGS)
    check("로그에 키 없음", not any(k in joined for k in (KEY_ID, KEY_SECRET, KEY_SEQ, NEW_SECRET)))


# ---------------------------------------------------------------- 가상 계좌
ACCOUNT_POSTS = ("config", "cash", "run", "sell", "reset", "copy", "archive", "delete")
ACCOUNT_GETS = ("", "/ledger", "/stats", "/bars?symbol=AAA")
BAD_IDS = ("..", "p_ZZZZZZZZ", "p_00000000", "p_" + "a" * 500, "%2e%2e", "P_00000000")


def fresh_world(minutes_days=0):
    """빈 저장소의 실행기를 API 에 끼웁니다. minutes_days 만큼의 지어낸 1분봉이 있습니다."""
    days = paper.DAYS[:2]
    minutes = {s: paper.walk(n, days, "1m", vol=0.0015) for n, s in enumerate(("AAA", "BBB", "CCC"), 11)}
    world = paper.World(days, minutes)
    status._hub = world.hub
    return world


def config_of(name="연습", **changes):
    return paper.make_raw(**{**paper.BUSY_RAW, "name": name, **changes})


def create(name="연습", cash=100_000, **changes):
    return post("/accounts", {"config": config_of(name, **changes), "cash": cash})


def new_id(name="연습", **changes):
    r = create(name, **changes)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["data"]["id"]


def act(aid, action, **extra):
    return post(f"/accounts/{aid}/run", {"action": action, **extra})


def data_of(response):
    return response.get_json()["data"]


def no_internal(response):
    text = json.dumps(response.get_json(), ensure_ascii=False)
    return not any(word in text for word in (".json", "Error", "Errno", "Traceback", "\\\\", TEMP.replace("\\", "/")))


def test_account_guard():
    """계좌 경로: 로그인, 출처, 형식, 번호"""
    fresh_world()
    aid = new_id()
    rules = {r.rule[len(BASE):] for r in trading_rules()}
    want = {"/overview", "/accounts", "/events", "/legacy/trades", "/accounts/<aid>"} | {
        f"/accounts/<aid>/{name}" for name in (*ACCOUNT_POSTS, "ledger", "stats", "bars")}
    check("계좌 경로가 모두 같은 블루프린트에 있음", want <= rules, str(want - rules))
    check("실거래 경로도 같은 블루프린트에 있음", {"/real/create", "/real/preflight", "/accounts/real", "/accounts/real/run"} <= rules)

    posts = ["/accounts", *(f"/accounts/{aid}/{name}" for name in ACCOUNT_POSTS)]
    wrong = [(p, code(post(p, {}, client=anon()))) for p in posts
             if code(post(p, {}, client=anon())) != (401, "LOGIN_REQUIRED")]
    check("쓰기 경로 비로그인 401", not wrong, str(wrong))
    for label, headers in (("다른 출처", {"Origin": "http://other.example"}), ("출처 없음", {}),
                           ("cross-site", {"Sec-Fetch-Site": "cross-site"})):
        wrong = [p for p in posts if code(post(p, {}, headers=headers)) != (403, "BAD_ORIGIN")]
        check(f"쓰기 경로 {label} 403", not wrong, str(wrong))
    wrong = [p for p in posts if post(p, {}, content_type="text/plain").status_code != 415]
    check("쓰기 경로 text/plain 415", not wrong, str(wrong))
    for label, raw, want_code in (("배열", "[1]", 422), ("NaN", '{"cash":NaN}', 422), ("1e999", '{"cash":1e999}', 422),
                                  ("깨진 JSON", "{", 422), ("너무 큼", '{"name":"' + "a" * 70_000 + '"}', 413)):
        wrong = [(p, r.status_code) for p in posts if (r := post(p, None, raw=raw)).status_code != want_code]
        check(f"쓰기 경로 본문 {label} → {want_code}", not wrong, str(wrong))
    wrong = [p for p in posts if "result" not in paths(post(p, {"result": 1}))]
    check("모르는 칸은 거절", not wrong, str(wrong))
    check("거절된 요청은 아무것도 바꾸지 않음", len(data_of(get("/overview"))) == 1
          and data_of(get(f"/accounts/{aid}"))["config"]["rev"] == 1)

    missing = get("/accounts/p_00000000").get_json()
    for bad in BAD_IDS:
        wrong = []
        for suffix in ACCOUNT_GETS:
            r = get(f"/accounts/{bad}{suffix}")
            if (r.status_code, r.get_json()) != (404, missing):
                wrong.append((suffix, r.status_code))
        for name in ACCOUNT_POSTS:
            r = post(f"/accounts/{bad}/{name}", {})
            if (r.status_code, r.get_json()) != (404, missing):
                wrong.append((name, r.status_code))
        r = get(f"/events?account={bad}")
        if bad != "%2e%2e" and (r.status_code, r.get_json()) != (404, missing):
            wrong.append(("events", r.status_code))
        check(f"번호 {bad[:12]} → 같은 404", not wrong, str(wrong))
    # "real" 은 실제 계좌의 자리입니다(api/trading_real.py). 만들기 전에는 읽을 것이 없고, 없는 일은 거절합니다
    wrong = [s for s in (*ACCOUNT_GETS, "") if get(f"/accounts/real{s}").status_code != 404]
    wrong += [n for n in ("config", "run", "sell") if post(f"/accounts/real/{n}", {}).status_code != 404]
    wrong += [n for n in ("cash", "reset", "copy", "archive", "delete") if code(post(f"/accounts/real/{n}", {})) != (422, "INVALID")]
    check("만들지 않은 실제 계좌 → 404, 할 수 없는 일은 422", not wrong and get("/events?account=real").status_code == 404, str(wrong))
    for query in ("/overview?x=1", f"/accounts/{aid}?x=1", f"/accounts/{aid}/ledger?limit=0",
                  f"/accounts/{aid}/ledger?limit=201", f"/accounts/{aid}/ledger?before=-1",
                  f"/accounts/{aid}/ledger?limit=1&limit=2", "/events?limit=abc", "/events?x=1",
                  f"/accounts/{aid}/bars", f"/accounts/{aid}/bars?symbol=AAA&bar=2m",
                  f"/accounts/{aid}/bars?symbol=AAA&bar=", "/legacy/trades", "/legacy/trades?mode=all",
                  "/legacy/trades?mode=real&limit=201"):
        r = get(query)
        check(f"조회 거절 {query.replace(aid, 'ID')}", code(r) == (422, "INVALID"), str(r.status_code))


def test_account_manage():
    """만들기·설정·입출금·복사·보관·삭제"""
    fresh_world()
    evil = "<img src=x onerror=alert(1)>"
    r = create(evil)
    meta = data_of(r)
    aid = meta["id"]
    check("만들기 201", r.status_code == 201 and {"id", "name", "market", "rev", "kind", "archived"} <= set(meta)
          and meta["rev"] == 1 and not meta["running"], str(r.get_json()))
    check("태그가 든 이름은 글자 그대로", meta["name"] == evil and data_of(get("/overview"))[0]["name"] == evil
          and data_of(get(f"/accounts/{aid}"))["name"] == evil and r.mimetype == "application/json")
    r = post("/accounts", {"config": {**config_of(), "bar": "3m"}, "cash": 100_000})
    check("틀린 설정 422 와 칸", code(r) == (422, "INVALID") and "bar" in paths(r), str(r.get_json()))
    for label, cash in (("글자", "100000"), ("참", True), ("음수", -1), ("너무 큼", 1e12)):
        r = post("/accounts", {"config": config_of(), "cash": cash})
        check(f"시작 금액 {label} 422", code(r) == (422, "INVALID") and "cash" in paths(r), str(r.get_json()))
    check("설정이 객체가 아니면 422", post("/accounts", {"config": [1], "cash": 1000}).status_code == 422)

    saved = {**config_of("새 이름"), "notify": "none"}
    first, second = [post(f"/accounts/{aid}/config", {"config": saved, "rev": 1}) for _ in range(2)]
    check("같은 rev 두 번: 한쪽만 성공", first.status_code == 200 and data_of(first)["rev"] == 2
          and data_of(first)["config"]["name"] == "새 이름" and code(second) == (409, "REV_CONFLICT"),
          str((first.status_code, second.status_code)))
    results_ = []
    threads = [threading.Thread(target=lambda: results_.append(
        post(f"/accounts/{aid}/config", {"config": saved, "rev": 2}).status_code)) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("동시에 저장해도 하나만", sorted(results_) == [200] + [409] * 7, str(results_))
    for label, rev in (("글자", "3"), ("참", True), ("소수", 3.0)):
        check(f"rev {label} 422", paths(post(f"/accounts/{aid}/config", {"config": saved, "rev": rev})) == ["rev"])
    r = post(f"/accounts/{aid}/config", {"config": {**saved, "market": "KR"}, "rev": 3})
    check("시장은 바꿀 수 없음", code(r) == (422, "INVALID") and paths(r) == ["market"])

    r = post(f"/accounts/{aid}/cash", {"op": "deposit", "amount": 500})
    check("넣기", r.status_code == 200 and data_of(r) == {"cash": 100_500, "invested": 100_500, "equity": 100_500},
          str(r.get_json()))
    r = post(f"/accounts/{aid}/cash", {"op": "withdraw", "amount": 1000})
    check("빼기", r.status_code == 200 and data_of(r)["cash"] == 99_500)
    r = post(f"/accounts/{aid}/cash", {"op": "withdraw", "amount": 999_999})
    check("현금보다 많이 빼면 422", code(r) == (422, "INVALID") and paths(r) == ["amount"])
    check("op 는 둘 중 하나", paths(post(f"/accounts/{aid}/cash", {"op": "take", "amount": 1})) == ["op"])
    for amount in ("1", True, None, -5):
        check(f"금액 {amount!r} 422", paths(post(f"/accounts/{aid}/cash", {"op": "deposit", "amount": amount}))
              == ["amount"])

    r = post(f"/accounts/{aid}/copy", {"name": "복사본"})
    check("복사 201, 설정만", r.status_code == 201 and data_of(r)["name"] == "복사본" and data_of(r)["id"] != aid
          and data_of(get(f"/accounts/{data_of(r)['id']}"))["cash"] == 100_000, str(r.get_json()))
    check("복사 이름 형식", post(f"/accounts/{aid}/copy", {"name": 3}).status_code == 422)

    for value in ("false", "true", 0, 1, None):
        r = post(f"/accounts/{aid}/archive", {"archived": value})
        check(f"archived {value!r} 422", paths(r) == ["archived"], str(r.get_json()))
    check("거절 뒤에도 보관 안 됨", not data_of(get(f"/accounts/{aid}"))["archived"])
    r = post(f"/accounts/{aid}/archive", {"archived": True})
    check("보관", r.status_code == 200 and data_of(r)["archived"])
    rev = data_of(r)["rev"]
    check("보관한 계좌의 설정 저장 422", code(post(f"/accounts/{aid}/config", {"config": saved, "rev": rev}))
          == (422, "INVALID"))
    check("보관한 계좌는 켜지 못함", act(aid, "start").status_code == 422)
    listed = {row["id"]: row for row in data_of(get("/overview"))}
    check("현황에는 보관한 계좌도", listed[aid]["archived"])
    check("다시 꺼내기", data_of(post(f"/accounts/{aid}/archive", {"archived": False}))["archived"] is False)

    r = post(f"/accounts/{aid}/reset", {"cash": 50_000})
    check("처음부터 다시", r.status_code == 200 and r.get_json()["data"]["id"] == aid
          and data_of(get(f"/accounts/{aid}"))["cash"] == 50_000, str(r.get_json()))
    check("처음부터 금액 확인", paths(post(f"/accounts/{aid}/reset", {"cash": "5"})) == ["cash"])
    r = post(f"/accounts/{aid}/delete", {"confirm_name": "다른 이름"})
    check("삭제: 이름이 다르면 422", code(r) == (422, "INVALID") and paths(r) == ["confirm_name"])
    check("삭제: 글자가 아니면 422", post(f"/accounts/{aid}/delete", {"confirm_name": 1}).status_code == 422)
    r = post(f"/accounts/{aid}/delete", {"confirm_name": "새 이름"})
    check("삭제", r.status_code == 200 and data_of(r) == {"id": aid} and get(f"/accounts/{aid}").status_code == 404)

    while True:
        r = create("많이")
        if r.status_code != 201:
            break
    active = [x for x in data_of(get("/overview")) if not x["archived"]]
    check("가상 계좌 10개 상한 409", code(r) == (409, "LIMIT_REACHED") and len(active) == 10, str(len(active)))
    check("상한이면 복사도 409", code(post(f"/accounts/{active[0]['id']}/copy", {"name": "x"})) == (409, "LIMIT_REACHED"))


def test_account_run():
    """켜기·멈춤·팔기, 상한, 자동 정지, 여러 스레드"""
    world = fresh_world()
    ids = [new_id(f"계좌 {n}") for n in range(6)]
    aid = ids[0]
    r = act(aid, "start")
    check("켜기", r.status_code == 200 and data_of(r)["run"]["running"] is True, str(r.get_json()))
    check("새로 사기 멈춤", data_of(act(aid, "pause_buy"))["run"]["buy_paused"] is True)
    check("다시 사기", data_of(act(aid, "resume_buy"))["run"]["buy_paused"] is False)
    for label, path, body in (("처음부터", "reset", {"cash": 1000}), ("보관", "archive", {"archived": True}),
                              ("삭제", "delete", {"confirm_name": "계좌 0"})):
        check(f"켜진 계좌 {label} 409", code(post(f"/accounts/{aid}/{path}", body)) == (409, "RUNNING"))
    check("모르는 action", paths(act(aid, "restart")) == ["action"])
    check("action 이 글자가 아니면 422", paths(act(aid, ["start"])) == ["action"])
    for value in ("true", 1, None):
        check(f"acknowledge {value!r} 422", paths(act(ids[1], "start", acknowledge=value)) == ["acknowledge"])
    check("가지고 있지 않은 종목 팔기 404", code(post(f"/accounts/{aid}/sell", {"symbol": "ZZZ"})) == (404, "NOT_FOUND"))
    check("종목이 글자가 아니면 422", paths(post(f"/accounts/{aid}/sell", {"symbol": ["AAA"]})) == ["symbol"])
    check("끄기", data_of(act(aid, "stop"))["run"]["running"] is False)
    check("꺼진 계좌 모두 팔기 409", code(act(aid, "sell_all_stop")) == (409, "STOPPED"))

    codes = [act(x, "start").status_code for x in ids[:5]]
    r = act(ids[5], "start")
    check("동시에 5개까지", codes == [200] * 5 and code(r) == (409, "LIMIT_REACHED"), str((codes, r.status_code)))
    [act(x, "stop") for x in ids]

    world.hub._crash(aid, KeyError("C:/secret/x.json"))
    r = act(aid, "start")
    check("자동 정지 계좌는 그냥 켜면 409", code(r) == (409, "AUTO_STOPPED") and no_internal(r), str(r.get_json()))
    detail = get(f"/accounts/{aid}")
    check("예외 이름 없이 보여 줌", no_internal(detail) and no_internal(get("/overview")) and no_internal(get("/events"))
          and data_of(detail)["auto_stop"] == data_of(detail)["run"]["auto_stop"]
          and "자동으로 멈췄습니다" in data_of(detail)["auto_stop"]["text"], str(data_of(detail)["auto_stop"]))
    r = act(aid, "start", acknowledge=True)
    check("acknowledge 면 켜짐", r.status_code == 200 and data_of(r)["run"]["running"]
          and data_of(r)["run"]["auto_stop"] is None, str(r.get_json()))
    act(aid, "stop")

    statuses = []

    def hammer(action):
        for _ in range(10):
            statuses.append(act(aid, action).status_code)
    threads = [threading.Thread(target=hammer, args=(a,)) for a in ("start", "stop") * 4]
    [t.start() for t in threads]
    [t.join() for t in threads]
    shown = data_of(get(f"/accounts/{aid}"))["run"]
    with open(os.path.join(world.root, aid, "run.json"), encoding="utf-8") as f:
        saved = json.load(f)
    check("빠르게 켜고 꺼도 마지막 상태가 파일과 같음", set(statuses) == {200} and shown == saved
          and AccountStore(world.root).run_state(aid).running == saved["running"], str((set(statuses), shown, saved)))

    with mock.patch.object(storage, "write_json", side_effect=OSError(13, "denied", "C:/secret/run.json")):
        r = post("/accounts", {"config": config_of(), "cash": 1000})
        check("저장 실패 500, 내부 문구 없음", code(r) == (500, "SAVE_FAILED") and no_internal(r)
              and "secret" not in r.get_data(as_text=True), str(r.get_json()))
        r = act(ids[1], "start")
        check("켜짐 저장 실패 500", code(r) == (500, "SAVE_FAILED") and no_internal(r), str(r.get_json()))


def test_account_views():
    """상세·장부·성적·차트·사건(거래가 있는 계좌)"""
    world = fresh_world()
    aid = new_id("거래")
    act(aid, "start")
    world.run_days(paper.DAYS[:1])
    day = paper.DAYS[1]
    world.run(day.open_ts, day.open_ts + 3600)

    detail = data_of(get(f"/accounts/{aid}"))
    symbols = (detail["decision"] or {}).get("symbols") or []
    check("상세 칸", {"config", "run", "cash", "holdings", "pending", "decision", "gaps", "hold"} <= set(detail))
    check("판단의 종목마다 이름", symbols and all(row["name"] == "예시" for row in symbols), str(symbols[:1]))
    check("걸린 주문마다 이름", all(row["name"] == "예시" for row in detail["pending"]), str(detail["pending"][:1]))
    cached = world.hub._rt[aid].decision_dict
    check("실행기가 기억한 판단은 바꾸지 않음", all("name" not in row for row in cached["symbols"]))

    page = data_of(get(f"/accounts/{aid}/ledger?limit=2"))
    older = data_of(get(f"/accounts/{aid}/ledger?before={page['next_before']}&limit=200"))
    check("장부 최신순·다음 쪽", len(page["rows"]) == 2 and page["rows"][0]["seq"] > page["rows"][1]["seq"]
          and older["rows"][0]["seq"] == page["rows"][1]["seq"] - 1 and older["next_before"] is None, str(page))
    check("장부: 칸 없이", get(f"/accounts/{aid}/ledger").status_code == 200)
    stats = data_of(get(f"/accounts/{aid}/stats"))
    check("성적", set(stats) == {"total", "by_method", "by_symbol", "curve"} and stats["curve"])
    chart = data_of(get(f"/accounts/{aid}/bars?symbol=AAA"))
    check("차트: bar 를 안 적으면 계좌의 판단 봉", chart["bar"] == "5m" and chart["bars"] and len(chart["bars"]) <= 400
          and len(chart["bars"][0]) == 6 and "marks" in chart, str(chart["bar"]))
    for bar in ("1m", "5m", "15m", "1d"):
        check(f"차트 {bar}", get(f"/accounts/{aid}/bars?symbol=AAA&bar={bar}").status_code == 200)
    check("모르는 종목 404", code(get(f"/accounts/{aid}/bars?symbol=ZZZ")) == (404, "NOT_FOUND"))

    rows = data_of(get("/events?limit=200"))
    check("사건 최신순", rows and set(rows[0]) == {"ts", "account_id", "type", "level", "text", "data"}
          and any(r["type"] == "FILL" for r in rows))
    check("계좌별·개수", all(r["account_id"] == aid for r in data_of(get(f"/events?account={aid}")))
          and len(data_of(get("/events?limit=1"))) == 1)

    held = new_id("보유")
    paper.seed_trade(world, held, paper.DAYS[0], "AAA", 100.0)
    holdings = data_of(get(f"/accounts/{held}"))["holdings"]
    check("보유 종목이 상세에 보임", [h["symbol"] for h in holdings] == ["AAA"], str(holdings))
    check("꺼진 계좌의 팔기 409", code(post(f"/accounts/{held}/sell", {"symbol": "AAA"})) == (409, "STOPPED"))
    act(held, "start")
    r = post(f"/accounts/{held}/sell", {"symbol": "AAA"})
    check("팔기", r.status_code == 200 and data_of(r)["run"]["sell_now"] == ["AAA"], str(r.get_json()))
    r = act(held, "sell_all_stop")
    check("보유가 있으면 모두 팔고 끄기 표시", r.status_code == 200 and data_of(r)["run"]["stop_when_flat"], str(r.get_json()))
    check("모두 파는 중에 다시 사기 409", code(act(held, "resume_buy")) == (409, "BUSY"))
    r = act(aid, "sell_all_stop")
    check("모두 팔고 끄기", r.status_code == 200 and {"run"} == set(data_of(r)), str(r.get_json()))

    with open(os.path.join(world.root, aid, "ledger.jsonl"), "r+", encoding="utf-8") as f:
        lines = f.readlines()
        f.seek(0)
        f.write("{broken\n" + "".join(lines[1:]))
        f.truncate()
    world.reopen()
    status._hub = world.hub
    r = get("/overview")
    check("깨진 장부: 현황에 파일 이름 없이", r.status_code == 200 and data_of(r)[0]["error"] and no_internal(r),
          str(r.get_json()))
    r = get(f"/accounts/{aid}")
    check("깨진 장부: 상세", r.status_code == 200 and data_of(r)["cash"] is None and no_internal(r), str(r.get_json()))
    for suffix in ("/ledger", "/stats"):
        r = get(f"/accounts/{aid}{suffix}")
        check(f"깨진 장부 {suffix} 409", code(r) == (409, "CORRUPT") and no_internal(r), str(r.get_json()))


def test_overview_speed():
    """현황: 파일·시세를 부르지 않고 50ms 안"""
    world = fresh_world()
    ids = [new_id(f"계좌 {n}") for n in range(10)]
    for x in ids[:5]:
        act(x, "start")
    world.run(paper.DAYS[0].open_ts, paper.DAYS[0].open_ts + 3600)
    calls, opened, real_open = dict(world.data.calls), [], open

    def spy(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)
    client = admin()
    with mock.patch("builtins.open", spy):
        r = get("/overview", client)
    check("계좌 10개", r.status_code == 200 and len(data_of(r)) == 10)
    check("파일을 열지 않음", not [p for p in opened if p.startswith(world.root)], str(opened[:3]))
    took = []
    for _ in range(20):
        began = time.perf_counter()
        assert get("/overview", client).status_code == 200
        took.append((time.perf_counter() - began) * 1000)
    took.sort()
    print(f"      /overview 계좌 10개: 가운데 {took[10]:.1f}ms, 가장 느림 {took[-1]:.1f}ms")
    check("50ms 안(이 PC)", took[10] < 50, f"{took[10]:.1f}ms")
    check("시세를 부르지 않음", world.data.calls == calls)


def test_legacy_and_pages():
    """옛 거래 기록, 새 화면"""
    check("기록이 없으면 빈 목록", data_of(get("/legacy/trades?mode=virtual_2")) == [])
    trades = [{"timestamp": f"2026-01-0{n} 10:00:00", "ticker": "AAA", "side": "BUY", "price": n, "qty": 1,
               "config_snapshot": {"x": 1}, "secret_field": "hidden-value"} for n in (1, 2, 3)]
    VwapConfigManager.save_trades(trades, "REAL")
    r = get("/legacy/trades?mode=real&limit=2")
    rows = data_of(r)
    check("최신순, 개수", [x["price"] for x in rows] == [3, 2], str(rows))
    check("정한 칸만", "hidden-value" not in r.get_data(as_text=True) and set(rows[0]) == set(trading_accounts._LEGACY_KEYS))

    def policy(response):       # 요청마다 다른 nonce 값만 빼고 비교
        return re.sub(r"'nonce-[^']+'", "'nonce'", response.headers["Content-Security-Policy"])

    lab_csp = policy(admin().get("/vwap/lab"))
    for path in ("/vwap/paper", "/vwap/help"):
        r = anon().get(path)
        check(f"{path} 비로그인은 로그인으로", r.status_code == 302
              and r.headers["Location"].endswith(f"/vwap/?next={path}"), str(r.headers.get("Location")))
        r = admin().get(path)
        mark = "paper-detail.js" if path == "/vwap/paper" else "trading/help.js"
        check(f"{path} 200, 내용", r.status_code == 200 and mark in r.get_data(as_text=True))
        check(f"{path} 스크립트 허용 목록이 /vwap/lab 과 같음", policy(r) == lab_csp, policy(r))


def main():
    for test in (test_auth, test_origin, test_body, test_calculations, test_results, test_method, test_lookup,
                 test_account_guard, test_account_manage, test_account_run, test_account_views, test_overview_speed,
                 test_legacy_and_pages, test_toss_keys):
        print(f"\n{test.__doc__}")
        try:
            test()
        except Exception:
            traceback.print_exc()
            check(f"{test.__name__} 실행", False, "예외")
    print("\n안전장치")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS and not paper.NET_ATTEMPTS, str(len(NET_ATTEMPTS) + len(paper.NET_ATTEMPTS)))
    check("운영 data/ 그대로", _hash_tree(REAL_DATA_DIR) == DATA_BEFORE)
    failed = [name for name, ok in RESULTS if not ok]
    print(f"\n결과: {len(RESULTS) - len(failed)}/{len(RESULTS)} 통과" + (f", 실패: {failed}" if failed else ""))
    shutil.rmtree(paper.TEMP, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
