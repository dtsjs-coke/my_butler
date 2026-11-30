"""
내 차 관리(/car) 라우트·인증·재인증 시도 제한·알림 루프 검증 — 설계 문서 7-3 의 T-A1~A10, T-N1~N7, T-S1, T-Z
+ 2차 확장(예약, 설계 10-10): T-PA1~PA3, T-PN1~PN3.
Flask test_client 와 가짜 Discord 객체만 쓰고, 네트워크·실제 Discord·Toss 호출은 모두 막는다(마지막에 0건이어야 통과).

운영 data/ 는 건드리지 않는다: 차량 저장소·알림 상태·VWAP 설정을 임시 폴더로 바꾸고, 시작·끝의 data/ 해시를 비교한다.

실행: PYTHONUTF8=1 venv312\\Scripts\\python.exe scripts\\test_car_api.py   (프로젝트 루트에서)
"""
import sys

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

import asyncio
import hashlib
import importlib.util
import io
import json
import logging
import os
import shutil
import socket
import tempfile
import traceback
from datetime import date, datetime, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
REAL_DATA_DIR = os.path.join(PROJECT_ROOT, "data")


def _hash_tree(path):
    out = {}
    for root, _d, files in os.walk(path):
        for name in sorted(files):
            fp = os.path.join(root, name)
            with open(fp, "rb") as f:
                out[os.path.relpath(fp, path)] = hashlib.sha256(f.read()).hexdigest()
    return out


DATA_BEFORE = _hash_tree(REAL_DATA_DIR) if os.path.isdir(REAL_DATA_DIR) else {}

TEST_TOKEN = "test-" + hashlib.sha256(os.urandom(16)).hexdigest()[:24]
os.environ["BUTLER_API_TOKEN"] = TEST_TOKEN

# --- 7-1 네트워크 차단 하네스 (모든 import 이전에 설치) ---------------------------------------------
import requests  # noqa: E402

NET_CALLS = []


def _blocked_request(self, method, url, *a, **kw):
    NET_CALLS.append(("requests", method, str(url).split("?")[0][:60]))
    raise RuntimeError("network blocked in test_car_api")


requests.sessions.Session.request = _blocked_request

_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_orig_connect = socket.socket.connect
_orig_create_connection = socket.create_connection


def _is_loopback(address):
    if isinstance(address, tuple) and address:
        return str(address[0]) in _LOOPBACK
    return True  # AF_UNIX 등 주소가 튜플이 아닌 경우(로컬)


def _guarded_connect(self, address):
    if not _is_loopback(address):
        NET_CALLS.append(("socket.connect", str(address)[:60]))
        raise OSError("network blocked in test_car_api")
    return _orig_connect(self, address)


def _guarded_create_connection(address, *a, **kw):
    if not _is_loopback(address):
        NET_CALLS.append(("create_connection", str(address)[:60]))
        raise OSError("network blocked in test_car_api")
    return _orig_create_connection(address, *a, **kw)


socket.socket.connect = _guarded_connect
socket.create_connection = _guarded_create_connection

# VWAP 하네스 재사용: VWAP 설정/거래 DATA_DIR 을 임시 폴더로, Discord 전송 no-op
import test_vwap_reliability as h  # noqa: E402
# VwapConfigManager.load_config() 는 호출마다 load_dotenv(override=True) 로 .env 를 다시 읽는다(0-5) → no-op 으로 막는다
import core.vwap.config_manager as _cm_module  # noqa: E402
_cm_module.load_dotenv = lambda *a, **k: False
import api.flask_app as fa  # noqa: E402  (이 import 가 .env 를 환경변수로 올린다 → 아래에서 제거)
import api.car_api as car_api  # noqa: E402
import api.vwap_api as va  # noqa: E402
from api import login_throttle as lt_mod  # noqa: E402
from core import car_alerts as ca  # noqa: E402
from core import car_manager as cm  # noqa: E402
from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402
import discord  # noqa: E402

for _k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_ACCOUNT_SEQ", "VWAP_ADMIN_PASSWORD", "DISCORD_TOKEN"):
    os.environ.pop(_k, None)
os.environ["BUTLER_API_TOKEN"] = TEST_TOKEN

# --- 임시 폴더: 차량 저장소 / 알림 상태 ---------------------------------------------------------------
TMP_ROOT = tempfile.mkdtemp(prefix="car_api_test_")
CAR_DIR = os.path.join(TMP_ROOT, "data")
os.makedirs(CAR_DIR)
cm.DATA_DIR = CAR_DIR
cm.CARS_FILE = os.path.join(CAR_DIR, "cars.json")
cm.BAK_FILE = os.path.join(CAR_DIR, "cars.bak.json")
ca.STATE_FILE = os.path.join(CAR_DIR, "car_alert_state.json")
fa.PROJECT_ROOT = TMP_ROOT

PW = "테스트비번-Zq9"
WRONG = "WRONG-pw-xyz-123"
NOW = datetime(2026, 11, 27, 10, 0, 0)
TODAY = NOW.date()
car_api._now = lambda: NOW  # 라우트가 쓰는 현재 시각 고정

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  -- {detail}")


# butler_auth 로그 캡처 (T-A8)
AUTH_LOG = []


class _ListHandler(logging.Handler):
    def emit(self, record):
        AUTH_LOG.append(record.getMessage())


_auth_logger = logging.getLogger("butler_auth")
_auth_logger.addHandler(_ListHandler())
_auth_logger.setLevel(logging.INFO)
_auth_logger.propagate = False
logging.getLogger("butler_car").addHandler(logging.NullHandler())


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


def new_throttle(**kw):
    clk = FakeClock()
    va.login_throttle = lt_mod.LoginThrottle(clock=clk, **kw)
    return clk


def set_admin_password(pw):
    cfg = VwapConfigManager.load_config()
    cfg["admin_password_hash"] = VwapCrypto.hash_password(pw)
    VwapConfigManager.save_config(cfg)


def anon():
    return fa.app.test_client()


def admin():
    c = fa.app.test_client()
    c.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return c


def reset_store():
    for n in os.listdir(CAR_DIR):
        os.remove(os.path.join(CAR_DIR, n))


def raw_bytes():
    with open(cm.CARS_FILE, "rb") as f:
        return f.read()


def jbody(r):
    return r.get_json(silent=True) or {}


def is_429(r, retry=None):
    b = jbody(r)
    ok = (r.status_code == 429 and set(b) == {"status", "reason", "retry_after"} and b.get("status") == "failed"
          and b.get("reason") == "too_many_attempts" and isinstance(b.get("retry_after"), int)
          and r.headers.get("Retry-After") == str(b.get("retry_after")))
    return ok and (retry is None or b.get("retry_after") == retry)


CAR_KEYS = {"id", "nickname", "model", "model_year", "plate", "odometer_km", "odometer_updated_at", "odometer_stale",
            "created_at", "updated_at"}
REC_KEYS = {"id", "car_id", "date", "category", "odometer_km", "cost_krw", "place", "memo", "next_interval_km",
            "next_interval_months", "base_odometer_km", "from_plan_id", "schedule_closed_at", "created_at", "updated_at",
            "schedule"}
SCHED_KEYS = {"due_date", "due_km", "due_km_basis", "remaining_days", "remaining_km", "status", "active", "inactive_reason"}
TRASH_REC_KEYS = {"id", "car_id", "car_nickname", "date", "category", "odometer_km", "cost_krw", "place", "memo",
                  "next_interval_km", "next_interval_months", "base_odometer_km", "from_plan_id", "schedule_closed_at",
                  "created_at", "updated_at", "deleted_at", "purge_at"}
TRASH_CAR_KEYS = {"id", "nickname", "model", "model_year", "plate", "odometer_km", "odometer_updated_at", "created_at",
                  "updated_at", "deleted_at", "purge_at", "record_count", "plan_count"}
# 예약(2차, 설계 10-8)
PLAN_KEYS = {"id", "car_id", "date", "category", "target_odometer_km", "expected_cost_krw", "place", "memo", "completed_at",
             "completed_record_id", "created_at", "updated_at", "remaining_days", "remaining_km", "status"}
TRASH_PLAN_KEYS = {"id", "car_id", "car_nickname", "date", "category", "target_odometer_km", "expected_cost_krw", "place",
                   "memo", "completed_at", "completed_record_id", "created_at", "updated_at", "deleted_at", "purge_at"}

ID0 = "0" * 12
ALL_ROUTES = [  # (method, path, json)
    ("GET", "/api/cars", None),
    ("POST", "/api/cars", {"nickname": "x"}),
    ("PUT", f"/api/cars/{ID0}", {"nickname": "x"}),
    ("POST", f"/api/cars/{ID0}/delete", {"password": PW}),
    ("POST", f"/api/cars/{ID0}/restore", {}),
    ("POST", f"/api/cars/{ID0}/records", {"date": "2026-11-20", "category": "etc"}),
    ("PUT", f"/api/car_records/{ID0}", {"memo": "x"}),
    ("DELETE", f"/api/car_records/{ID0}", None),
    ("POST", f"/api/car_records/{ID0}/restore", {}),
    # 예약 6개 (설계 10-8)
    ("POST", f"/api/cars/{ID0}/plans", {"date": "2026-12-15", "category": "etc"}),
    ("PUT", f"/api/car_plans/{ID0}", {"memo": "x"}),
    ("DELETE", f"/api/car_plans/{ID0}", None),
    ("POST", f"/api/car_plans/{ID0}/restore", {}),
    ("POST", f"/api/car_plans/{ID0}/complete", {}),
    ("POST", f"/api/car_plans/{ID0}/reopen", {}),
]


def mk_car(c, nick="아반떼", **extra):
    r = c.post("/api/cars", json=dict({"nickname": nick}, **extra))
    return jbody(r).get("car", {})


def mk_rec(c, car_id, **extra):
    r = c.post(f"/api/cars/{car_id}/records", json=dict({"date": "2026-11-20", "category": "engine_oil"}, **extra))
    return r, jbody(r).get("record", {})


# ----------------------------------------------------------------------------------------------------
def test_a1_unauth():
    print("\nT-A1. 미로그인 / 토큰만으로는 접근 불가")
    reset_store()
    c = anon()
    r = c.get("/car")
    # 기존 api.auth.login_redirect 는 quote(safe="/") 라 슬래시를 그대로 둔다(/vwap/?next=/car). %2F 형태와 같은 뜻이다.
    check("GET /car → 302 /vwap/?next=/car (= next=%2Fcar)", r.status_code == 302
          and r.headers.get("Location", "").endswith(("/vwap/?next=/car", "/vwap/?next=%2Fcar")), (r.status_code, r.headers.get("Location")))
    codes = []
    for m, p, j in ALL_ROUTES:
        r = c.open(p, method=m, json=j)
        codes.append((r.status_code, jbody(r).get("reason")))
    check(f"T-PA1 모든 /api/cars*·/api/car_records*·/api/car_plans* ({len(ALL_ROUTES)}개, 예약 6개 포함) → 401 unauthorized",
          set(codes) == {(401, "unauthorized")} and len(ALL_ROUTES) == 15, codes)
    codes = [c.open(p, method=m, json=j, headers={"X-Butler-Token": TEST_TOKEN}).status_code for m, p, j in ALL_ROUTES]
    check("X-Butler-Token 만 있어도 전부 401 (API 토큰 접근 불가)", set(codes) == {401}, codes)
    r = c.get("/car", headers={"X-Butler-Token": TEST_TOKEN})
    check("토큰만으로 /car 페이지도 302", r.status_code == 302)
    check("미로그인 요청이 저장소를 만들지 않음", not os.path.exists(cm.CARS_FILE))


def test_a2_roundtrip():
    print("\nT-A2. 로그인 후 CRUD 왕복, 응답 키 집합")
    reset_store()
    c = admin()
    r = c.post("/api/cars", json={"nickname": "아반떼", "model": "아반떼 CN7", "model_year": 2022,
                                   "plate": "12가3456", "odometer_km": 48200})
    b = jbody(r)
    car = b.get("car", {})
    check("POST /api/cars → 200, car 키 집합", r.status_code == 200 and b.get("status") == "success" and set(car) == CAR_KEYS,
          (r.status_code, set(car) ^ CAR_KEYS))
    check("odometer_updated_at = 오늘, stale False", car.get("odometer_updated_at") == "2026-11-27" and car.get("odometer_stale") is False)
    cid = car["id"]
    r, rec = mk_rec(c, cid, odometer_km=48200, cost_krw=89000, place="블루핸즈", memo="0W-20\n에어필터",
                    next_interval_km=10000, next_interval_months=12)
    b = jbody(r)
    check("POST records → 200, record/car/odometer_updated 키", r.status_code == 200 and set(b) == {"status", "record", "car", "odometer_updated"}
          and set(rec) == REC_KEYS and set(rec["schedule"]) == SCHED_KEYS and set(b["car"]) == CAR_KEYS, (r.status_code, set(b)))
    check("record.schedule 값(설계 4-2 예시 + due_km_basis)", rec["schedule"] == {
        "due_date": "2027-11-20", "due_km": 58200, "due_km_basis": "record", "remaining_days": 358,
        "remaining_km": 10000, "status": "ok", "active": True, "inactive_reason": None}, rec["schedule"])
    check("odometer_updated False(같은 값)", b["odometer_updated"] is False)
    r2, rec2 = mk_rec(c, cid, category="wash", date="2026-11-25", odometer_km=48900)
    check("주행거리가 더 큰 기록 → odometer_updated True, car.odometer_km 갱신", jbody(r2)["odometer_updated"] is True
          and jbody(r2)["car"]["odometer_km"] == 48900)

    r = c.get("/api/cars")
    b = jbody(r)
    check("GET /api/cars → 200, 최상위 키(+plan_date_max)", r.status_code == 200
          and set(b) == {"status", "categories", "settings", "today", "plan_date_max", "cars", "trash"}, set(b))
    check("categories 7개·키", len(b["categories"]) == 7 and set(b["categories"][0]) == {"id", "label", "supersede", "schedulable", "hidden"})
    check("cars[0] 키 = 차량 키 + records + plans, 기록 키 집합", set(b["cars"][0]) == CAR_KEYS | {"records", "plans"}
          and all(set(x) == REC_KEYS for x in b["cars"][0]["records"]))

    r = c.put(f"/api/cars/{cid}", json={"odometer_km": 49100, "plate": ""})
    check("PUT car → 200, 부분 수정 + 문자열 비우기", r.status_code == 200 and jbody(r)["car"]["odometer_km"] == 49100
          and jbody(r)["car"]["plate"] == "" and jbody(r)["car"]["nickname"] == "아반떼" and set(jbody(r)["car"]) == CAR_KEYS)
    r = c.put(f"/api/car_records/{rec['id']}", json={"memo": "수정", "schedule_closed": True})
    b = jbody(r)
    check("PUT record → 200, schedule_closed 반영", r.status_code == 200 and b["record"]["memo"] == "수정"
          and b["record"]["schedule"]["inactive_reason"] == "closed" and set(b) == {"status", "record", "car", "odometer_updated"}, b)
    r = c.delete(f"/api/car_records/{rec['id']}")
    b = jbody(r)
    check("DELETE record → 200 record_id/deleted_at/purge_at", r.status_code == 200
          and set(b) == {"status", "record_id", "deleted_at", "purge_at"} and b["purge_at"] == "2026-12-27 10:00:00", b)
    r = c.delete(f"/api/car_records/{rec['id']}")
    check("다시 DELETE → 409 already_deleted", r.status_code == 409 and jbody(r).get("reason") == "already_deleted")
    r = c.put(f"/api/car_records/{rec['id']}", json={"memo": "x"})
    check("휴지통 기록 PUT → 409 deleted", r.status_code == 409 and jbody(r).get("reason") == "deleted")
    b = jbody(c.get("/api/cars"))
    check("trash.records 키 집합", len(b["trash"]["records"]) == 1 and set(b["trash"]["records"][0]) == TRASH_REC_KEYS, b["trash"])
    r = c.post(f"/api/car_records/{rec['id']}/restore")
    check("기록 복원 → 200 record", r.status_code == 200 and set(jbody(r)) == {"status", "record"} and set(jbody(r)["record"]) == REC_KEYS)
    r = c.post(f"/api/car_records/{rec['id']}/restore")
    check("다시 복원 → 409 not_deleted", r.status_code == 409 and jbody(r).get("reason") == "not_deleted")

    new_throttle()
    set_admin_password(PW)
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW})
    b = jbody(r)
    check("차량 삭제(재인증) → 200 car_id/deleted_at/purge_at", r.status_code == 200 and set(b) == {"status", "car_id", "deleted_at", "purge_at"}
          and b["car_id"] == cid, b)
    b = jbody(c.get("/api/cars"))
    check("삭제 후 cars 비고 trash.cars 키 집합·record_count", b["cars"] == [] and len(b["trash"]["cars"]) == 1
          and set(b["trash"]["cars"][0]) == TRASH_CAR_KEYS and b["trash"]["cars"][0]["record_count"] == 2, b["trash"])
    r = c.post(f"/api/cars/{cid}/records", json={"date": "2026-11-20", "category": "etc"})
    check("휴지통 차량에 기록 추가 → 409 car_deleted", r.status_code == 409 and jbody(r).get("reason") == "car_deleted")
    r = c.post(f"/api/car_records/{rec['id']}/restore")
    check("휴지통 차량의 기록 복원 → 409 car_deleted", r.status_code == 409 and jbody(r).get("reason") == "car_deleted")
    r = c.put(f"/api/cars/{cid}", json={"nickname": "z"})
    check("휴지통 차량 PUT → 409 deleted", r.status_code == 409 and jbody(r).get("reason") == "deleted")
    r = c.post(f"/api/cars/{cid}/restore")
    check("차량 복원 → 200 car", r.status_code == 200 and set(jbody(r)) == {"status", "car"} and set(jbody(r)["car"]) == CAR_KEYS)
    r = c.post(f"/api/cars/{cid}/restore")
    check("다시 복원 → 409 not_deleted", r.status_code == 409 and jbody(r).get("reason") == "not_deleted")
    r = c.post("/api/cars", json={"nickname": ""})
    check("검증 실패 형식: 400 invalid_field + field + detail", r.status_code == 400
          and jbody(r) == {"status": "failed", "reason": "invalid_field", "field": "nickname", "detail": "required"}, jbody(r))
    r = c.put(f"/api/cars/{'f' * 12}", json={"nickname": "x"})
    check("없는 차량 → 404 not_found", r.status_code == 404 and jbody(r) == {"status": "failed", "reason": "not_found"})
    r = c.post("/api/cars", json={"nickname": "x" * 5, "plate": "<b>x</b>&\"'"})
    check("plate 에 <> 허용(서버는 문자열로 저장, 화면이 textContent 로 처리)", r.status_code == 200)


def test_a3_body():
    print("\nT-A3. 본문 규칙")
    reset_store()
    c = admin()
    r = c.post("/api/cars", data={"nickname": "x"})
    check("form 전송 → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body", (r.status_code, jbody(r)))
    r = c.post("/api/cars", data=json.dumps({"nickname": "x"}), content_type="text/plain")
    check("Content-Type text/plain → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    r = c.post("/api/cars", json=["a"])
    check("JSON 배열 → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    r = c.post("/api/cars", data="{not json", content_type="application/json")
    check("깨진 JSON → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    big = json.dumps({"nickname": "x", "memo": "a" * 17000})
    r = c.post("/api/cars", data=big, content_type="application/json")
    check("16KB 초과(Content-Length 있음) → 413 too_large", r.status_code == 413 and jbody(r).get("reason") == "too_large", (r.status_code, jbody(r)))
    r = c.post("/api/cars", input_stream=io.BytesIO(big.encode()), content_type="application/json")
    check("16KB 초과(Content-Length 없음, chunked 와 같음) → 413 too_large", r.status_code == 413 and jbody(r).get("reason") == "too_large",
          (r.status_code, jbody(r)))
    ok_body = json.dumps({"nickname": "x"}).encode()
    r = c.post("/api/cars", input_stream=io.BytesIO(ok_body), content_type="application/json")
    check("작은 본문은 Content-Length 없이도 정상(200)", r.status_code == 200, (r.status_code, jbody(r)))
    for label, body in (("NaN", '{"nickname":"x","odometer_km":NaN}'), ("Infinity", '{"nickname":"x","odometer_km":Infinity}'),
                        ("1e999", '{"nickname":"x","odometer_km":1e999}')):
        r = c.post("/api/cars", data=body, content_type="application/json")
        check(f"{label} → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body", (r.status_code, jbody(r)))
    deep = "[" * 5000 + "]" * 5000
    r = c.post("/api/cars", data=deep, content_type="application/json")
    check("깊이 5000 중첩 → 400 invalid_body (500 아님)", r.status_code == 400 and jbody(r).get("reason") == "invalid_body", (r.status_code, jbody(r)))
    r = c.post("/api/cars", data='{"nickname":"x","a":' + deep + "}", content_type="application/json")
    check("객체 안 깊은 중첩 → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body", (r.status_code, jbody(r)))
    n = len(jbody(c.get("/api/cars"))["cars"])
    check("위 실패 요청들은 아무것도 저장하지 않음(성공한 1건뿐)", n == 1, n)
    # 삭제 라우트도 같은 본문 규칙
    new_throttle()
    set_admin_password(PW)
    cid = jbody(c.get("/api/cars"))["cars"][0]["id"]
    r = c.post(f"/api/cars/{cid}/delete", data={"password": PW})
    check("차량 삭제에 form 전송 → 400 invalid_body (비밀번호 검사 전)", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")


def test_a4_ids():
    print("\nT-A4. 잘못된 id 형식")
    c = admin()
    bad = ["ABCDEF123456", "0" * 13, "0" * 11, "zzzzzzzzzzzz", "..%2Fx", "%2e%2e", "a b"]
    codes = []
    for b in bad:
        for m, p, j in (("PUT", f"/api/cars/{b}", {"nickname": "x"}), ("POST", f"/api/cars/{b}/delete", {"password": "x"}),
                        ("POST", f"/api/cars/{b}/restore", {}), ("POST", f"/api/cars/{b}/records", {"date": "2026-11-20", "category": "etc"}),
                        ("PUT", f"/api/car_records/{b}", {"memo": "x"}), ("DELETE", f"/api/car_records/{b}", None),
                        ("POST", f"/api/car_records/{b}/restore", {}),
                        ("POST", f"/api/cars/{b}/plans", {"date": "2026-12-15", "category": "etc"}),
                        ("PUT", f"/api/car_plans/{b}", {"memo": "x"}), ("DELETE", f"/api/car_plans/{b}", None),
                        ("POST", f"/api/car_plans/{b}/restore", {}), ("POST", f"/api/car_plans/{b}/complete", {}),
                        ("POST", f"/api/car_plans/{b}/reopen", {})):
            codes.append(c.open(p, method=m, json=j).status_code)
    check(f"잘못된 id → 전부 404 ({len(codes)}건)", set(codes) == {404}, sorted(set(codes)))
    new_throttle()
    set_admin_password(PW)
    for i in range(7):
        c.post("/api/cars/ABCDEF123456/delete", json={"password": WRONG})
    r = c.post(f"/api/cars/{ID0}/delete", json={"password": PW})
    check("잘못된 id 의 삭제 요청은 비밀번호 시도 예산을 쓰지 않음(조회 없이 404) → 올바른 id 형식은 정상 판정", r.status_code == 404, r.status_code)


def test_a5_delete_reauth():
    print("\nT-A5. 차량 삭제 재인증")
    reset_store()
    set_admin_password(PW)
    c = admin()
    new_throttle()
    cid = mk_car(c)["id"]
    r = c.post(f"/api/cars/{cid}/delete", json={"password": WRONG})
    check("틀린 비밀번호 → 403 invalid_password (401 아님)", r.status_code == 403 and jbody(r) == {"status": "failed", "reason": "invalid_password"},
          (r.status_code, jbody(r)))
    check("틀렸으면 차량은 그대로", len(jbody(c.get("/api/cars"))["cars"]) == 1)
    r = c.post(f"/api/cars/{cid}/delete", json={})
    check("password 키 없음 → 403 invalid_password", r.status_code == 403 and jbody(r).get("reason") == "invalid_password")
    r = c.post(f"/api/cars/{cid}/delete", json={"password": 12345})
    check("password 숫자 → 403 invalid_password", r.status_code == 403 and jbody(r).get("reason") == "invalid_password")
    r = c.post(f"/api/cars/{cid}/delete", json={"password": None})
    check("password null → 403 invalid_password", r.status_code == 403 and jbody(r).get("reason") == "invalid_password")
    r = c.post(f"/api/cars/{ID0}/delete", json={"password": WRONG})
    check("없는 차량 + 틀린 비밀번호 → 403 (비밀번호 판정이 조회보다 먼저, 존재 여부를 알려주지 않음)", r.status_code == 403)
    new_throttle()
    r = c.post(f"/api/cars/{ID0}/delete", json={"password": PW})
    check("없는 차량 + 올바른 비밀번호 → 404 not_found", r.status_code == 404 and jbody(r).get("reason") == "not_found")
    new_throttle()
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW})
    check("올바른 비밀번호 → 200, 휴지통", r.status_code == 200 and jbody(r).get("car_id") == cid
          and len(jbody(c.get("/api/cars"))["trash"]["cars"]) == 1)
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW})
    check("이미 휴지통 → 409 already_deleted", r.status_code == 409 and jbody(r).get("reason") == "already_deleted")
    set_admin_password("")  # 해시를 비움: 어떤 비밀번호도 통과하지 못해야 한다
    new_throttle()
    cid2 = mk_car(c, "둘째")["id"]
    r = c.post(f"/api/cars/{cid2}/delete", json={"password": PW})
    check("admin 해시가 없으면 어떤 비밀번호도 403", r.status_code == 403)
    set_admin_password(PW)


def test_a6_throttle():
    print("\nT-A6. 차량 삭제 시도 제한 (고정 시계)")
    reset_store()
    set_admin_password(PW)
    c = admin()
    clk = new_throttle()
    cid = mk_car(c)["id"]
    ip = {"Cf-Connecting-IP": "203.0.113.5"}
    codes = [c.post(f"/api/cars/{cid}/delete", json={"password": WRONG}, headers=ip).status_code for _ in range(5)]
    check("1~5번째 틀림 → 모두 403", codes == [403] * 5, codes)
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW}, headers=ip)
    check("6번째는 올바른 비밀번호여도 429 + retry_after=900 + Retry-After 헤더(/vwap/login 과 같은 형식)", is_429(r, 900),
          (r.status_code, jbody(r), r.headers.get("Retry-After")))
    check("429 일 때 차량은 삭제되지 않음", len(jbody(c.get("/api/cars"))["cars"]) == 1)
    clk.advance(899)
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW}, headers=ip)
    check("899초 경과 → 여전히 429, retry_after=1", is_429(r, 1))
    other = c.post(f"/api/cars/{cid}/delete", json={"password": WRONG}, headers={"Cf-Connecting-IP": "203.0.113.6"})
    check("다른 클라이언트 키는 영향 없음(403)", other.status_code == 403)
    clk.advance(1)
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW}, headers=ip)
    check("900초 경과 → 다시 허용(올바른 비밀번호 200)", r.status_code == 200, (r.status_code, jbody(r)))


def test_a7_shared_budget():
    print("\nT-A7. 로그인과 삭제 재인증의 시도 예산 공유")
    reset_store()
    set_admin_password(PW)
    c = admin()
    ip = {"Cf-Connecting-IP": "198.51.100.77"}
    new_throttle()
    cid = mk_car(c)["id"]
    for _ in range(5):
        c.post(f"/api/cars/{cid}/delete", json={"password": WRONG}, headers=ip)
    r = anon().post("/vwap/login", json={"password": PW}, headers=ip)
    check("삭제 API 에서 5번 틀림 → /vwap/login 이 올바른 비밀번호로도 429", is_429(r), (r.status_code, jbody(r)))
    new_throttle()
    cid = jbody(c.get("/api/cars"))["cars"][0]["id"]
    codes = [anon().post("/vwap/login", json={"password": WRONG}, headers=ip).status_code for _ in range(5)]
    check("로그인 5번 실패(401)", codes == [401] * 5, codes)
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW}, headers=ip)
    check("로그인 5번 실패 → 삭제 API 가 올바른 비밀번호로도 429", is_429(r), (r.status_code, jbody(r)))
    check("429 로 막힌 동안 차량은 그대로", len(jbody(c.get("/api/cars"))["cars"]) == 1)
    # 같은 인스턴스를 호출 시점에 읽는지(이름 복사 import 금지): 인스턴스를 바꿔 끼우면 즉시 반영
    new_throttle()
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW}, headers=ip)
    check("va.login_throttle 을 새 인스턴스로 바꾸면 삭제 API 도 즉시 그 인스턴스를 씀(잠금 해제)", r.status_code == 200, r.status_code)
    import inspect
    from api import reauth
    src = inspect.getsource(reauth)
    check("reauth.py 는 login_throttle 이름을 복사 import 하지 않고, 별도 LoginThrottle 인스턴스도 만들지 않음",
          "from api.vwap_api import" not in src and "LoginThrottle(" not in src and "vwap_api.login_throttle" in src)


def test_a8_no_password_leak():
    print("\nT-A8. 비밀번호가 응답·로그·파일에 남지 않음")
    reset_store()
    set_admin_password(PW)
    c = admin()
    new_throttle()
    del AUTH_LOG[:]
    cid = mk_car(c)["id"]
    responses = []
    for pw in (WRONG, WRONG, PW):
        r = c.post(f"/api/cars/{cid}/delete", json={"password": pw}, headers={"Cf-Connecting-IP": "192.0.2.9"})
        responses.append(r.get_data(as_text=True) + str(dict(r.headers)))
    blob = "\n".join(responses)
    check("응답 본문·헤더에 비밀번호 없음", WRONG not in blob and PW not in blob)
    check("butler_auth 로그에 비밀번호 없음(실패 로그는 키·횟수만)", AUTH_LOG and all(WRONG not in m and PW not in m for m in AUTH_LOG), AUTH_LOG[-2:])
    found = []
    for base in (CAR_DIR, h.TMP_DIR):
        for root, _d, files in os.walk(base):
            for n in files:
                with open(os.path.join(root, n), "rb") as f:
                    data = f.read()
                if WRONG.encode() in data or PW.encode() in data:
                    found.append(n)
    check("임시 data 파일(cars.json·.bak·VWAP 설정)에 비밀번호 평문 없음", not found, found)


def test_a9_corrupt():
    print("\nT-A9. store_corrupt (503, 파일 그대로)")
    reset_store()
    set_admin_password(PW)
    c = admin()
    new_throttle()
    cid = mk_car(c)["id"]
    _, rec = mk_rec(c, cid)
    with open(cm.CARS_FILE, "w", encoding="utf-8") as f:
        f.write("{")
    before = raw_bytes()
    results = {
        "GET /api/cars": c.get("/api/cars"),
        "POST /api/cars": c.post("/api/cars", json={"nickname": "x"}),
        "PUT car": c.put(f"/api/cars/{cid}", json={"nickname": "y"}),
        "POST records": c.post(f"/api/cars/{cid}/records", json={"date": "2026-11-20", "category": "etc"}),
        "PUT record": c.put(f"/api/car_records/{rec['id']}", json={"memo": "m"}),
        "DELETE record": c.delete(f"/api/car_records/{rec['id']}"),
        "restore record": c.post(f"/api/car_records/{rec['id']}/restore"),
        "restore car": c.post(f"/api/cars/{cid}/restore"),
        "delete car": c.post(f"/api/cars/{cid}/delete", json={"password": PW}),
        "POST plans": c.post(f"/api/cars/{cid}/plans", json={"date": "2026-12-15", "category": "etc"}),
        "PUT plan": c.put(f"/api/car_plans/{ID0}", json={"memo": "m"}),
        "DELETE plan": c.delete(f"/api/car_plans/{ID0}"),
        "restore plan": c.post(f"/api/car_plans/{ID0}/restore"),
        "complete plan": c.post(f"/api/car_plans/{ID0}/complete", json={}),
        "reopen plan": c.post(f"/api/car_plans/{ID0}/reopen"),
    }
    bad = {k: (r.status_code, jbody(r).get("reason")) for k, r in results.items()
           if not (r.status_code == 503 and jbody(r) == {"status": "failed", "reason": "store_corrupt"})}
    check("GET/POST/PUT/DELETE/restore/차량 삭제/예약 6개 전부 503 store_corrupt", not bad, bad)
    check("깨진 파일은 한 바이트도 바뀌지 않음, .bak/.tmp 생성 없음", raw_bytes() == before
          and not os.path.exists(cm.CARS_FILE + ".tmp"))


def test_a10_page():
    print("\nT-A10. 페이지 / 토큰 노출")
    reset_store()
    c = admin()
    r = c.get("/car")
    html = r.get_data(as_text=True)
    env_token = ""
    try:
        from dotenv import dotenv_values
        env_token = (dotenv_values(os.path.join(PROJECT_ROOT, ".env")).get("BUTLER_API_TOKEN") or "").strip()
    except Exception:
        pass
    check(f"로그인 후 GET /car → 200 ({len(html)}B)", r.status_code == 200, r.status_code)
    check("페이지 HTML 에 BUTLER_API_TOKEN 값(테스트 토큰·로컬 .env 토큰) 0건", TEST_TOKEN not in html and (not env_token or env_token not in html))
    with mock.patch.object(car_api, "render_template", side_effect=car_api.TemplateNotFound("car.html")):
        r = c.get("/car")
        check("car.html 이 없어도 /car 는 500 이 아니라 안내 페이지(200)", r.status_code == 200 and "BUTLER" not in r.get_data(as_text=True))


# ----------------------------------------------------------------------------------------------------
# 알림 (T-N)
# ----------------------------------------------------------------------------------------------------
def item(key="r1|2026-12-01|", status="upcoming", **kw):
    base = {"record_id": key.split("|")[0], "car_id": "c" * 12, "nickname": "아반떼", "category": "etc", "label": "기타",
            "due_date": "2026-12-01", "due_km": None, "remaining_days": 4, "remaining_km": None, "status": status,
            "car_odometer_km": 1000, "odometer_updated_at": "2026-11-20", "odometer_stale": False, "key": key}
    base.update(kw)
    return base


def test_n1_select():
    print("\nT-N1. select_alerts")
    t0 = date(2026, 11, 27)
    up, od = item(status="upcoming"), item(status="overdue")
    st = {"version": 1, "sent": {}}
    check("처음 → 보냄", ca.select_alerts([up], st, t0) == [up])
    st = {"version": 1, "sent": {up["key"]: {"level": "upcoming", "sent_on": "2026-11-27"}}}
    check("같은 upcoming 재실행 → 안 보냄", ca.select_alerts([up], st, t0) == [])
    check("upcoming → overdue → 보냄", ca.select_alerts([od], st, t0) == [od])
    st = {"version": 1, "sent": {od["key"]: {"level": "overdue", "sent_on": "2026-11-27"}}}
    check("overdue 6일 후 → 안 보냄", ca.select_alerts([od], st, t0 + timedelta(days=6)) == [])
    check("overdue 7일 후 → 보냄(재알림)", ca.select_alerts([od], st, t0 + timedelta(days=7)) == [od])
    check("overdue → upcoming 으로 내려가도 보내지 않음", ca.select_alerts([up], st, t0 + timedelta(days=30)) == [])
    with mock.patch.object(ca, "OVERDUE_REMIND_DAYS", 0):
        check("OVERDUE_REMIND_DAYS=0 → 재알림 없음", ca.select_alerts([od], st, t0 + timedelta(days=365)) == [])
    st = {"version": 1, "sent": {od["key"]: {"level": "overdue", "sent_on": "깨짐"}}}
    check("sent_on 이 깨져 있으면 다시 보냄", ca.select_alerts([od], st, t0) == [od])
    check("status 가 ok/unknown 인 항목은 보내지 않음", ca.select_alerts([item(status="ok"), item(status="unknown")], {"sent": {}}, t0) == [])


class FakeChannel:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send(self, **kw):
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(kw)


class FakeClient:
    def __init__(self, channel):
        self.channel = channel
        self.asked = []

    def get_channel(self, cid):
        self.asked.append(cid)
        return self.channel

    async def wait_until_ready(self):
        return None


def run_cycle(client, now):
    asyncio.run(ca._cycle(client, now))


def seed_overdue_car():
    """기한 경과 예정 1건 + 임박 1건이 있는 차량. 차량번호·메모 같은 민감값을 일부러 넣는다."""
    reset_store()
    car = cm.add_car({"nickname": "@everyone 아반떼", "plate": "99허9999", "odometer_km": 1000}, datetime(2026, 11, 1, 9, 0))
    over, _c, _u = cm.add_record(car["id"], {"date": "2026-01-01", "category": "inspection", "odometer_km": 500, "cost_krw": 12345,
                                              "place": "비밀장소", "memo": "비밀메모", "next_interval_months": 6},
                                 datetime(2026, 11, 1, 9, 0))
    soon, _c, _u = cm.add_record(car["id"], {"date": "2026-05-30", "category": "insurance_tax", "next_interval_months": 6},
                                 datetime(2026, 11, 1, 9, 0))  # 11/30 → 3일 남음(upcoming)
    return car, over, soon


def test_n3_n4_cycle():
    print("\nT-N3/N4. _cycle: 시간대·채널 없음·전송 실패·멘션·민감정보")
    car, over, soon = seed_overdue_car()
    if os.path.exists(ca.STATE_FILE):
        os.remove(ca.STATE_FILE)
    ch = FakeChannel()
    cl = FakeClient(ch)
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 4242):
        # 영구삭제 확인용: 31일 전에 지운 기록
        old, _c, _u = cm.add_record(car["id"], {"date": "2026-10-01", "category": "wash"}, datetime(2026, 10, 1, 9, 0))
        cm.delete_record(old["id"], datetime(2026, 10, 20, 9, 0))
        run_cycle(cl, datetime(2026, 11, 27, 8, 59))
        check("T-N3 08:59 → 전송 안 함, 채널 조회도 안 함", ch.sent == [] and cl.asked == [])
        check("T-N3 08:59 → 영구삭제는 수행(만료 기록 제거)", old["id"] not in {r["id"] for r in json.load(open(cm.CARS_FILE, encoding="utf-8"))["records"]})
        run_cycle(cl, datetime(2026, 11, 27, 21, 0))
        check("T-N3 21:00 → 전송 안 함(09~20시만)", ch.sent == [])
        run_cycle(cl, datetime(2026, 11, 27, 9, 0))
        check("T-N3 09:00 → 임베드 1개 전송(항목 2건 묶음)", len(ch.sent) == 1 and len(ch.sent[0]["embed"].fields) == 2, ch.sent)
        kw = ch.sent[0]
        check("T-N4 allowed_mentions 가 AllowedMentions.none()", kw["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict(),
              kw["allowed_mentions"].to_dict())
        text = json.dumps(kw["embed"].to_dict(), ensure_ascii=False)
        check("T-N4 별명이 @everyone 이어도 그대로 문자열로만 들어감", "@everyone 아반떼" in text)
        check("T-N4 메시지에 차량번호·메모·장소·비용 없음", not any(s in text for s in ("99허9999", "비밀메모", "비밀장소", "12345", "12,345")), text)
        check("T-N3/N4 임베드 내용: 기한 경과/임박 표기·km·예정일", "[기한 경과]" in text and "[임박]" in text and "정기점검" in text
              and "2026-07-01" in text and "보험·세금" in text, text)
        state = json.load(open(ca.STATE_FILE, encoding="utf-8"))
        check("전송 성공한 항목만 상태에 기록(키=record_id|due_date|due_km)", set(state["sent"]) == {f"{over['id']}|2026-07-01|", f"{soon['id']}|2026-11-30|"}
              and state["sent"][f"{over['id']}|2026-07-01|"] == {"level": "overdue", "sent_on": "2026-11-27"}, state)
        run_cycle(cl, datetime(2026, 11, 27, 10, 0))
        check("같은 날 재실행 → 중복 전송 없음", len(ch.sent) == 1)
        run_cycle(cl, datetime(2026, 12, 3, 10, 0))
        check("6일 뒤: 기존 overdue 는 재알림 아님, 임박→경과로 바뀐 항목(보험·세금)만 전송", len(ch.sent) == 2
              and len(ch.sent[1]["embed"].fields) == 1 and "보험·세금" in ch.sent[1]["embed"].fields[0].name, len(ch.sent))
        run_cycle(cl, datetime(2026, 12, 4, 10, 0))
        check("7일 뒤 → 처음 경과였던 항목만 재알림(임베드 1개, 필드 1개)", len(ch.sent) == 3 and len(ch.sent[2]["embed"].fields) == 1
              and "정기점검" in ch.sent[2]["embed"].fields[0].name)

        # 채널 None → 상태 미기록, 다음 회차 재시도
        os.remove(ca.STATE_FILE)
        none_client = FakeClient(None)
        run_cycle(none_client, datetime(2026, 11, 27, 9, 0))
        run_cycle(none_client, datetime(2026, 11, 27, 10, 0))
        check("T-N3 채널 None → 상태 파일을 만들지 않음(다음 회차에 재시도)", not os.path.exists(ca.STATE_FILE) and len(none_client.asked) == 2)
        ch2 = FakeChannel()
        run_cycle(FakeClient(ch2), datetime(2026, 11, 27, 11, 0))
        check("T-N3 채널이 생기면 다음 회차에 보냄", len(ch2.sent) == 1)
        # send 예외 → 상태 미기록, 루프 계속
        os.remove(ca.STATE_FILE)
        bad = FakeChannel(fail=True)
        try:
            run_cycle(FakeClient(bad), datetime(2026, 11, 27, 12, 0))
            raised = False
        except Exception:
            raised = True
        check("T-N3 send() 예외 → 사이클이 예외를 밖으로 내지 않음", raised is False)
        st_after = ca.load_alert_state()
        check("T-N3 send() 예외 → 상태 미기록", st_after["sent"] == {}, st_after)
        ch3 = FakeChannel()
        run_cycle(FakeClient(ch3), datetime(2026, 11, 27, 13, 0))
        check("T-N3 전송 실패 뒤 다음 회차에 재전송", len(ch3.sent) == 1)

        # loop 래퍼는 예외를 삼켜 죽지 않음
        async def boom(*a, **k):
            raise RuntimeError("x")
        with mock.patch.object(ca, "_cycle", boom):
            try:
                asyncio.run(ca.car_alert_loop.coro(cl))
                survived = True
            except Exception:
                survived = False
        check("T-N3 car_alert_loop 본문은 _cycle 예외를 삼킴(루프가 죽지 않음)", survived)

        # T-N2: 예정 변경 → 새 키로 다시 알림 / 예정 종료·삭제 → 상태 키 정리
        os.remove(ca.STATE_FILE)
        ch4 = FakeChannel()
        c4 = FakeClient(ch4)
        run_cycle(c4, datetime(2026, 11, 27, 9, 0))
        sent_first = len(ch4.sent)
        cm.update_record(soon["id"], {"next_interval_months": 7}, datetime(2026, 11, 27, 9, 30))  # 12/30 → 33일 남음(ok)
        run_cycle(c4, datetime(2026, 11, 27, 10, 0))
        state = ca.load_alert_state()
        check("T-N2 예정이 바뀌면(키 변경) 옛 키는 정리됨", f"{soon['id']}|2026-11-30|" not in state["sent"], state)
        cm.update_record(soon["id"], {"next_interval_months": 6}, datetime(2026, 11, 27, 10, 30))  # 다시 11/30 → 새로 알림(키는 같지만 상태가 정리됐으므로)
        run_cycle(c4, datetime(2026, 11, 27, 11, 0))
        check("T-N2 예정을 되돌리면 정리됐던 키라 다시 알림", len(ch4.sent) == sent_first + 1, (sent_first, len(ch4.sent)))
        cm.update_record(over["id"], {"schedule_closed": True}, datetime(2026, 11, 27, 11, 30))
        cm.delete_record(soon["id"], datetime(2026, 11, 27, 11, 30))
        run_cycle(c4, datetime(2026, 11, 27, 12, 0))
        check("T-N2 예정 완료·기록 삭제 → 상태 키 전부 정리", ca.load_alert_state()["sent"] == {}, ca.load_alert_state())
        # 손상 회차에는 정리하지 않음
        before_state = json.dumps({"version": 1, "sent": {"keep|2026-01-01|": {"level": "overdue", "sent_on": "2026-11-01"}}})
        with open(ca.STATE_FILE, "w", encoding="utf-8") as f:
            f.write(before_state)
        good = open(cm.CARS_FILE, "rb").read()
        with open(cm.CARS_FILE, "w", encoding="utf-8") as f:
            f.write("{")
        ch5 = FakeChannel()
        run_cycle(FakeClient(ch5), datetime(2026, 11, 27, 13, 0))
        check("T-N3 cars.json 손상 → 회차 건너뜀(전송·상태 정리 없음, 파일 그대로)", ch5.sent == [] and open(ca.STATE_FILE, encoding="utf-8").read() == before_state
              and open(cm.CARS_FILE, "rb").read() == b"{")
        with open(cm.CARS_FILE, "wb") as f:
            f.write(good)


def test_n5_chunking():
    print("\nT-N5. 임베드 분할")
    items = [item(key=f"{i:012x}|2026-12-01|", status="overdue" if i % 2 else "upcoming", nickname="가" * 30, label="보험·세금",
                  due_km=100000 + i, remaining_km=-i, car_odometer_km=200000, odometer_stale=True, odometer_updated_at="2026-01-01")
             for i in range(30)]
    pairs = ca.build_alert_messages(items)
    check("30개 항목 → 임베드 2개 이상", len(pairs) >= 2, len(pairs))
    check("각 임베드 필드 25개 이하", all(len(e.fields) <= 25 for e, _ in pairs), [len(e.fields) for e, _ in pairs])
    check("각 임베드 총 글자 6,000자 이하", all(len(e) <= 6000 for e, _ in pairs), [len(e) for e, _ in pairs])
    check("모든 항목이 정확히 한 번씩 담김", sorted(i["key"] for _, its in pairs for i in its) == sorted(i["key"] for i in items))
    check("필드 이름 256자·값 1024자 이하", all(len(f.name) <= 256 and len(f.value) <= 1024 for e, _ in pairs for f in e.fields))
    one = ca.build_alert_messages([item(status="upcoming")])
    check("항목 1개 → 임베드 1개", len(one) == 1 and len(one[0][0].fields) == 1)
    srt = ca.build_alert_messages([item(key="a|x|", status="upcoming", remaining_days=1), item(key="b|y|", status="overdue", remaining_days=-5)])
    check("기한 경과가 먼저 나옴", srt[0][0].fields[0].name.startswith("🔴"))


def test_n6_n7():
    print("\nT-N6/N7. start_car_alerts · 상태 파일 손상")
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 0), mock.patch.object(ca.car_alert_loop, "start") as st:
        ca.start_car_alerts(FakeClient(None))
        check("T-N6 CAR_CHANNEL_ID=0 → 루프를 시작하지 않음", st.call_count == 0)
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 4242), mock.patch.object(ca.car_alert_loop, "start") as st, \
            mock.patch.object(ca.car_alert_loop, "is_running", return_value=False):
        ca.start_car_alerts(FakeClient(None))
        check("CAR_CHANNEL_ID 설정 → 루프 시작 1회", st.call_count == 1)
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 4242), mock.patch.object(ca.car_alert_loop, "start") as st, \
            mock.patch.object(ca.car_alert_loop, "is_running", return_value=True):
        ca.start_car_alerts(FakeClient(None))
        check("이미 실행 중이면 다시 시작하지 않음", st.call_count == 0)
    check("루프 주기 60분", ca.car_alert_loop.minutes == 60 and ca.SEND_HOUR_START == 9 and ca.SEND_HOUR_END == 21
          and ca.OVERDUE_REMIND_DAYS == 7)
    import config.constants as consts
    check("constants.CAR_CHANNEL_ID 기본값/타입", isinstance(consts.CAR_CHANNEL_ID, int))
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("CAR_CHANNEL_ID", None)
        import importlib
        reloaded = importlib.reload(consts)
        check("CAR_CHANNEL_ID 환경변수 없으면 기본값 1575546490452058163", reloaded.CAR_CHANNEL_ID == 1575546490452058163)
        os.environ["CAR_CHANNEL_ID"] = "abc"
        check("잘못된 값이면 죽지 않고 기본값", importlib.reload(consts).CAR_CHANNEL_ID == 1575546490452058163)
        os.environ["CAR_CHANNEL_ID"] = "0"
        check("0 이면 0(알림 끔)", importlib.reload(consts).CAR_CHANNEL_ID == 0)
        os.environ.pop("CAR_CHANNEL_ID", None)
        importlib.reload(consts)
    for content in ("{", "[]", '{"sent": 1}', "", "\x00\x01"):
        with open(ca.STATE_FILE, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            ok = ca.load_alert_state() == {"version": 1, "sent": {}}
        except Exception as e:  # noqa: BLE001
            ok = False
            print(repr(e))
        check(f"T-N7 알림 상태 파일 {content[:12]!r} → 빈 상태로 시작(예외 없음)", ok)
    os.remove(ca.STATE_FILE)
    check("T-N7 파일 없음 → 빈 상태", ca.load_alert_state() == {"version": 1, "sent": {}})
    ca.save_alert_state({"version": 1, "sent": {"k": {"level": "upcoming", "sent_on": "2026-11-27"}}})
    check("save/load 왕복, .tmp 잔존 없음", ca.load_alert_state()["sent"]["k"]["level"] == "upcoming"
          and not [n for n in os.listdir(CAR_DIR) if n.endswith(".tmp")])


# ----------------------------------------------------------------------------------------------------
# 2차 확장: 예약(미래 일정) API (T-PA1~PA3) / 예약 알림 (T-PN1~PN3) — 설계 10-8, 10-6, 10-10
# ----------------------------------------------------------------------------------------------------
def test_pa2_pa3_plans():
    print("\nT-PA2/PA3. 예약 CRUD·완료·완료 취소 왕복, 응답 키 집합, 본문·id 규칙, GET /api/cars 추가분")
    reset_store()
    set_admin_password(PW)
    c = admin()
    cid = mk_car(c, odometer_km=1000)["id"]
    r = c.post(f"/api/cars/{cid}/plans", json={"date": "2026-12-15", "category": "inspection", "expected_cost_krw": 150000,
                                               "place": "블루핸즈", "memo": "오전 10시"})
    b = jbody(r)
    plan = b.get("plan", {})
    check("T-PA2 POST plans → 200, {status, plan} + 예약 키 집합(10-8-1)", r.status_code == 200 and set(b) == {"status", "plan"}
          and set(plan) == PLAN_KEYS, (r.status_code, set(plan) ^ PLAN_KEYS))
    check("T-PA2 값: 18일 남음·ok, 완료 필드 null", plan.get("remaining_days") == 18 and plan.get("status") == "ok"
          and plan.get("remaining_km") is None and plan.get("completed_at") is None and plan.get("target_odometer_km") is None, plan)
    pid = plan["id"]

    r = c.put(f"/api/car_plans/{pid}", json={"memo": "수정", "target_odometer_km": 1500})
    b = jbody(r)
    check("T-PA2 PUT plan → 200 {status, plan}, 목표 km 로 remaining_km 500 → upcoming", r.status_code == 200 and set(b) == {"status", "plan"}
          and b["plan"]["memo"] == "수정" and b["plan"]["remaining_km"] == 500 and b["plan"]["status"] == "upcoming", b)

    r = c.post(f"/api/cars/{cid}/plans", json={"date": "2026-11-20", "category": "etc"})
    check("T-PA2 지난 날짜 → 400 invalid_field/date/past_date", r.status_code == 400 and jbody(r) == {
        "status": "failed", "reason": "invalid_field", "field": "date", "detail": "past_date"}, jbody(r))
    r = c.post(f"/api/cars/{cid}/plans", json={"date": "2035-01-01", "category": "etc"})
    check("T-PA2 3년 초과 → 400 too_far", r.status_code == 400 and jbody(r).get("detail") == "too_far", jbody(r))

    b = jbody(c.get("/api/cars"))
    check("T-PA3 GET /api/cars: plan_date_max·settings.plan_max_months·cars[].plans·trash.plans", b.get("plan_date_max") == "2029-11-27"
          and b["settings"] == {"upcoming_km": 500, "upcoming_days": 7, "trash_days": 30, "odometer_stale_days": 30,
                                "plan_max_months": 36}
          and [set(x) for x in b["cars"][0]["plans"]] == [PLAN_KEYS] and b["trash"]["plans"] == [], b)

    r = c.delete(f"/api/car_plans/{pid}")
    b = jbody(r)
    check("T-PA2 DELETE plan → 200 plan_id/deleted_at/purge_at", r.status_code == 200 and set(b) == {"status", "plan_id", "deleted_at", "purge_at"}
          and b["plan_id"] == pid and b["purge_at"] == "2026-12-27 10:00:00", b)
    r = c.delete(f"/api/car_plans/{pid}")
    check("T-PA2 다시 DELETE → 409 already_deleted", r.status_code == 409 and jbody(r).get("reason") == "already_deleted")
    r = c.put(f"/api/car_plans/{pid}", json={"memo": "x"})
    check("T-PA2 휴지통 예약 PUT → 409 deleted", r.status_code == 409 and jbody(r).get("reason") == "deleted")
    b = jbody(c.get("/api/cars"))
    check("T-PA3 trash.plans 키 집합(car_nickname·purge_at 포함), cars[].plans 는 빔",
          [set(x) for x in b["trash"]["plans"]] == [TRASH_PLAN_KEYS] and b["cars"][0]["plans"] == [], b["trash"])
    r = c.post(f"/api/car_plans/{pid}/restore")
    check("T-PA2 restore → 200 {status, plan}", r.status_code == 200 and set(jbody(r)) == {"status", "plan"}
          and set(jbody(r)["plan"]) == PLAN_KEYS)
    r = c.post(f"/api/car_plans/{pid}/restore")
    check("T-PA2 다시 restore → 409 not_deleted", r.status_code == 409 and jbody(r).get("reason") == "not_deleted")

    r = c.post(f"/api/car_plans/{pid}/complete", json={"date": "2026-12-10"})
    check("T-PA2 complete: 미래 날짜 → 400 future_date(기록 필드명), 예약은 그대로", r.status_code == 400 and jbody(r) == {
        "status": "failed", "reason": "invalid_field", "field": "date", "detail": "future_date"}
          and len(jbody(c.get("/api/cars"))["cars"][0]["plans"]) == 1, jbody(r))
    r = c.post(f"/api/car_plans/{pid}/complete", json={"odometer_km": 1200, "cost_krw": 99000})
    b = jbody(r)
    rec = b.get("record", {})
    check("T-PA2 complete → 200 {status, record, plan, car, odometer_updated}", r.status_code == 200
          and set(b) == {"status", "record", "plan", "car", "odometer_updated"}, (r.status_code, set(b)))
    check("T-PA2 complete: 기록 키 집합·from_plan_id·기본값(날짜=오늘, 종류=예약), 예약 완료 필드, 차량 주행거리 갱신",
          set(rec) == REC_KEYS and rec["from_plan_id"] == pid and rec["date"] == "2026-11-27" and rec["category"] == "inspection"
          and rec["cost_krw"] == 99000 and b["plan"]["completed_at"] == "2026-11-27 10:00:00"
          and b["plan"]["completed_record_id"] == rec["id"] and b["odometer_updated"] is True and b["car"]["odometer_km"] == 1200, b)
    g = jbody(c.get("/api/cars"))
    check("T-PA2 완료한 예약은 cars[].plans 에서 사라지고 기록 목록에 생김", g["cars"][0]["plans"] == []
          and rec["id"] in {x["id"] for x in g["cars"][0]["records"]})
    again = [c.post(f"/api/car_plans/{pid}/complete", json={}), c.put(f"/api/car_plans/{pid}", json={"memo": "x"}),
             c.delete(f"/api/car_plans/{pid}")]
    check("T-PA2 완료된 예약: 다시 complete / PUT / DELETE → 전부 409 completed",
          [r_.status_code for r_ in again] == [409] * 3 and [jbody(r_).get("reason") for r_ in again] == ["completed"] * 3,
          [(r_.status_code, jbody(r_)) for r_ in again])

    r = c.post(f"/api/car_plans/{pid}/reopen")
    b = jbody(r)
    check("T-PA2 reopen → 200 {status, plan, trashed_record_id}, 완료 취소·기록은 휴지통", r.status_code == 200
          and set(b) == {"status", "plan", "trashed_record_id"} and b["trashed_record_id"] == rec["id"]
          and b["plan"]["completed_at"] is None and b["plan"]["completed_record_id"] is None, b)
    g = jbody(c.get("/api/cars"))
    check("T-PA2 reopen 후: 예약 다시 활성, 기록은 trash.records, 차량 주행거리는 안 내려감(1200)",
          [x["id"] for x in g["cars"][0]["plans"]] == [pid] and rec["id"] in {x["id"] for x in g["trash"]["records"]}
          and g["cars"][0]["odometer_km"] == 1200, g)
    r = c.post(f"/api/car_plans/{pid}/reopen")
    check("T-PA2 미완료 reopen → 409 not_completed", r.status_code == 409 and jbody(r).get("reason") == "not_completed")

    # 본문 규칙(예약 라우트도 기록과 같음)
    r = c.post(f"/api/cars/{cid}/plans", data={"date": "2026-12-15", "category": "etc"})
    check("T-PA2 plans POST form 전송 → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    r = c.put(f"/api/car_plans/{pid}", data={"memo": "x"})
    check("T-PA2 plan PUT form 전송 → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    r = c.post(f"/api/car_plans/{pid}/complete")
    check("T-PA2 complete 본문 없음(JSON 객체 아님) → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    big = json.dumps({"date": "2026-12-15", "category": "etc", "memo": "a" * 17000})
    r = c.post(f"/api/cars/{cid}/plans", data=big, content_type="application/json")
    check("T-PA2 plans POST 16KB 초과 → 413 too_large", r.status_code == 413 and jbody(r).get("reason") == "too_large")
    r = c.post(f"/api/cars/{cid}/plans", data='{"date":"2026-12-15","category":"etc","target_odometer_km":NaN}',
               content_type="application/json")
    check("T-PA2 NaN → 400 invalid_body", r.status_code == 400 and jbody(r).get("reason") == "invalid_body")
    r = c.post(f"/api/cars/{'f' * 12}/plans", json={"date": "2026-12-15", "category": "etc"})
    check("T-PA2 없는 차량에 예약 → 404 not_found", r.status_code == 404 and jbody(r) == {"status": "failed", "reason": "not_found"})
    r = c.post(f"/api/car_plans/{'f' * 12}/reopen")
    check("T-PA2 없는 예약 reopen → 404", r.status_code == 404)

    # 차량 휴지통 → 예약 쓰기는 car_deleted
    new_throttle()
    p2 = jbody(c.post(f"/api/cars/{cid}/plans", json={"date": "2026-12-20", "category": "etc"}))["plan"]["id"]
    p3 = jbody(c.post(f"/api/cars/{cid}/plans", json={"date": "2026-12-21", "category": "etc"}))["plan"]["id"]
    c.delete(f"/api/car_plans/{p2}")
    r = c.post(f"/api/cars/{cid}/delete", json={"password": PW})
    check("T-PA2 차량 삭제(재인증) 성공", r.status_code == 200, (r.status_code, jbody(r)))
    g = jbody(c.get("/api/cars"))
    check("T-PA3 trash.cars[].plan_count = 휴지통 아닌 미완료 예약 수(2), 차량째 휴지통이면 trash.plans 는 비어 보임",
          g["trash"]["cars"][0]["plan_count"] == 2 and g["trash"]["plans"] == [], g["trash"])
    got = {
        "POST plans": c.post(f"/api/cars/{cid}/plans", json={"date": "2026-12-15", "category": "etc"}),
        "PUT": c.put(f"/api/car_plans/{p3}", json={"memo": "x"}),
        "DELETE": c.delete(f"/api/car_plans/{p3}"),
        "restore": c.post(f"/api/car_plans/{p2}/restore"),
        "complete": c.post(f"/api/car_plans/{p3}/complete", json={}),
    }
    bad = {k: (r_.status_code, jbody(r_).get("reason")) for k, r_ in got.items()
           if not (r_.status_code == 409 and jbody(r_).get("reason") == "car_deleted")}
    check("T-PA2 휴지통 차량: 예약 추가·수정·삭제·복원·완료 → 409 car_deleted", not bad, bad)
    c.post(f"/api/cars/{cid}/restore")
    g = jbody(c.get("/api/cars"))
    check("T-PA2 차량 복원 → 예약이 삭제 전 상태 그대로(개별 삭제한 예약은 휴지통 유지)",
          {x["id"] for x in g["cars"][0]["plans"]} == {pid, p3} and [x["id"] for x in g["trash"]["plans"]] == [p2], g)


def plan_item(status="upcoming", key="plan:p1aaaaaaaaaa|2026-12-01|", **kw):
    base = item(key=key, status=status)
    base.update({"kind": "plan", "plan_id": "p1aaaaaaaaaa"})
    base.update(kw)
    return base


def test_pn1_levels():
    print("\nT-PN1. 예약 단계 알림(upcoming → d1 → today → overdue → 7일마다) + 기존 레벨 호환")
    t0 = date(2026, 11, 27)
    key = "plan:p1aaaaaaaaaa|2026-12-01|"
    up, d1, td, od = (plan_item(s_) for s_ in ("upcoming", "d1", "today", "overdue"))

    def st(level, on="2026-11-27"):
        return {"version": 1, "sent": {key: {"level": level, "sent_on": on}}}

    check("_LEVEL 순서 upcoming < d1 < today < overdue", ca._LEVEL == {"upcoming": 1, "d1": 2, "today": 3, "overdue": 4})
    check("처음(upcoming) → 보냄", ca.select_alerts([up], {"version": 1, "sent": {}}, t0) == [up])
    check("같은 날 재실행 → 안 보냄", ca.select_alerts([up], st("upcoming"), t0) == [])
    check("upcoming → d1 → 보냄", ca.select_alerts([d1], st("upcoming"), t0) == [d1])
    check("d1 재실행 → 안 보냄", ca.select_alerts([d1], st("d1"), t0) == [])
    check("d1 → today → 보냄", ca.select_alerts([td], st("d1"), t0) == [td])
    check("today 재실행 → 안 보냄", ca.select_alerts([td], st("today"), t0) == [])
    check("today → overdue → 보냄", ca.select_alerts([od], st("today"), t0) == [od])
    check("overdue 6일 후 → 안 보냄", ca.select_alerts([od], st("overdue"), t0 + timedelta(days=6)) == [])
    check("overdue 7일 후 → 재알림", ca.select_alerts([od], st("overdue"), t0 + timedelta(days=7)) == [od])
    check("단계를 건너뛰어 들어오면(처음부터 today) 그 단계 1번만", ca.select_alerts([td], {"version": 1, "sent": {}}, t0) == [td]
          and ca.select_alerts([td], st("today"), t0 + timedelta(days=3)) == [])
    check("레벨이 내려가도(날짜를 뒤로 고침) 보내지 않음: today → upcoming", ca.select_alerts([up], st("today"), t0) == [])
    check("d1·today 는 overdue 와 달리 날이 지나도 재알림 없음", ca.select_alerts([d1], st("d1"), t0 + timedelta(days=30)) == []
          and ca.select_alerts([td], st("today"), t0 + timedelta(days=30)) == [])
    # 기존(기록 예정) 상태 파일 호환: 키 형식·레벨 이름 그대로 유효
    rec_up = item(key="r1aaaaaaaaaa|2026-12-01|", status="upcoming")
    rec_od = item(key="r1aaaaaaaaaa|2026-12-01|", status="overdue")
    old_state = {"version": 1, "sent": {"r1aaaaaaaaaa|2026-12-01|": {"level": "upcoming", "sent_on": "2026-11-27"}}}
    check("기존 상태 파일(레벨 이름 upcoming)을 그대로 읽어 같은 단계는 다시 안 울림, overdue 로 올라가면 울림",
          ca.select_alerts([rec_up], old_state, t0) == [] and ca.select_alerts([rec_od], old_state, t0) == [rec_od])
    # 필드 제목 / 본문
    for status_, label in (("upcoming", "[예약 임박]"), ("d1", "[예약 내일]"), ("today", "[예약 오늘]"), ("overdue", "[예약 지남]")):
        name, _value = ca._field_for(plan_item(status_))
        check(f"필드 제목 {label}", label in name and "아반떼 · 기타" in name, name)
    _n, v_od = ca._field_for(plan_item("overdue"))
    _n, v_up = ca._field_for(plan_item("upcoming"))
    check("overdue 본문 끝에만 '완료했다면 대시보드에서 완료 처리하세요' 안내", v_od.endswith("처리하세요") and "처리하세요" not in v_up, (v_od, v_up))
    _n, v1 = ca._field_for(plan_item("upcoming", odometer_stale=True, due_km=None))
    _n, v2 = ca._field_for(plan_item("upcoming", odometer_stale=True, due_km=2000, remaining_km=500))
    _n, v3 = ca._field_for(item(status="upcoming", odometer_stale=True))
    check("주행거리 기준일 안내: 목표 km 없는 예약엔 생략, 목표 km 있는 예약·기록 예정(기존 동작)엔 표시",
          "※" not in v1 and "※" in v2 and "※" in v3, (v1, v2, v3))
    _n, v4 = ca._field_for(plan_item("upcoming", due_km=2000, remaining_km=500, car_odometer_km=1500))
    check("목표 km 가 있으면 '예정 …km (현재 …, …km 남음)' 줄이 붙음", "예정 2,000km (현재 1,500km, 500km 남음)" in v4, v4)


def test_pn2_keys():
    print("\nT-PN2. 예약 키: 변경 시 새 키, 완료·삭제 시 정리, 기존 상태 파일 호환")
    reset_store()
    t_create = datetime(2026, 11, 1, 9, 0)
    car = cm.add_car({"nickname": "아반떼", "odometer_km": 1000}, t_create)
    p = cm.add_plan(car["id"], {"date": "2026-12-01", "category": "inspection"}, t_create)
    items = cm.collect_active_plans(TODAY)
    old_key = items[0]["key"] if items else None
    check("collect_active_plans 항목: kind=plan, 키 = plan:<id>|<date>|<목표km 빈칸>", len(items) == 1 and old_key == f"plan:{p['id']}|2026-12-01|"
          and items[0]["kind"] == "plan" and items[0]["plan_id"] == p["id"] and items[0]["status"] == "upcoming"
          and items[0]["remaining_days"] == 4, items)
    check("항목에 차량번호·메모·장소·비용 필드가 없음", not ({"plate", "memo", "place", "expected_cost_krw"} & set(items[0])), set(items[0]))
    cm.add_record(car["id"], {"date": "2026-05-30", "category": "insurance_tax", "next_interval_months": 6}, t_create)
    sch = cm.collect_active_schedules(TODAY)
    check("기록 예정 항목: kind=schedule 추가, 키 형식(record_id|due_date|due_km) 불변", len(sch) == 1 and sch[0]["kind"] == "schedule"
          and sch[0]["key"] == f"{sch[0]['record_id']}|2026-11-30|", sch)

    state = {"version": 1, "sent": {old_key: {"level": "upcoming", "sent_on": "2026-11-27"}}}
    cm.update_plan(p["id"], {"date": "2026-12-02"}, NOW)
    new_items = cm.collect_active_plans(TODAY)
    pruned = ca.prune_state(state, {i["key"] for i in new_items})
    check("예약 날짜를 바꾸면 키가 바뀌어 옛 키는 정리되고, 새 키는 upcoming 부터 다시 시작",
          new_items[0]["key"] == f"plan:{p['id']}|2026-12-02|" and old_key not in pruned["sent"]
          and ca.select_alerts([new_items[0]], pruned, TODAY) == [new_items[0]])
    cm.update_plan(p["id"], {"target_odometer_km": 1500}, NOW)
    check("목표 km 를 넣어도 키가 바뀜(…|1500)", cm.collect_active_plans(TODAY)[0]["key"] == f"plan:{p['id']}|2026-12-02|1500")
    key_now = cm.collect_active_plans(TODAY)[0]["key"]
    state2 = {"version": 1, "sent": {key_now: {"level": "upcoming", "sent_on": "2026-11-27"}}}
    cm.complete_plan(p["id"], {}, NOW)
    check("완료하면 활성 목록에서 빠져 상태 키 정리", cm.collect_active_plans(TODAY) == []
          and key_now not in ca.prune_state(state2, {i["key"] for i in cm.collect_active_plans(TODAY)})["sent"])
    p2 = cm.add_plan(car["id"], {"date": "2026-12-05", "category": "wash"}, NOW)
    k2 = cm.collect_active_plans(TODAY)[0]["key"]
    cm.delete_plan(p2["id"], NOW)
    check("삭제하면 활성 목록에서 빠져 상태 키 정리", cm.collect_active_plans(TODAY) == []
          and k2 not in ca.prune_state({"version": 1, "sent": {k2: {"level": "upcoming", "sent_on": "2026-11-27"}}}, set())["sent"])

    # 운영 중인 기존 상태 파일(기록 예정 키만 있음)을 그대로 읽어 기존 예정이 다시 울리지 않는다
    car2, over, soon = seed_overdue_car()
    with open(ca.STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "sent": {f"{over['id']}|2026-07-01|": {"level": "overdue", "sent_on": "2026-11-27"},
                                          f"{soon['id']}|2026-11-30|": {"level": "upcoming", "sent_on": "2026-11-27"}}}, f)
    ch = FakeChannel()
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 4242):
        run_cycle(FakeClient(ch), datetime(2026, 11, 27, 9, 0))
    st_after = ca.load_alert_state()
    check("기존 상태 파일 + 기존 예정 → 다시 울리지 않음(전송 0건), 키·레벨 이름 유지", ch.sent == []
          and set(st_after["sent"]) == {f"{over['id']}|2026-07-01|", f"{soon['id']}|2026-11-30|"}
          and st_after["sent"][f"{over['id']}|2026-07-01|"]["level"] == "overdue", st_after)
    os.remove(ca.STATE_FILE)


def test_pn3_cycle():
    print("\nT-PN3. _cycle: 예약 + 기록 예정이 한 임베드에 레벨순, 제목 [예약 …], 민감정보·멘션")
    car, over, soon = seed_overdue_car()
    if os.path.exists(ca.STATE_FILE):
        os.remove(ca.STATE_FILE)
    t = datetime(2026, 11, 27, 9, 0)
    p_up = cm.add_plan(car["id"], {"date": "2026-11-29", "category": "tire", "place": "비밀장소2", "memo": "비밀메모2",
                                   "expected_cost_krw": 77777}, t)
    p_td = cm.add_plan(car["id"], {"date": "2026-11-27", "category": "wash"}, t)
    p_od = cm.add_plan(car["id"], {"date": "2026-11-26", "category": "parts"}, t)
    ch = FakeChannel()
    cl = FakeClient(ch)
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 4242):
        run_cycle(cl, t)
        check("임베드 1개, 필드 5개(기록 예정 2 + 예약 3)", len(ch.sent) == 1 and len(ch.sent[0]["embed"].fields) == 5, ch.sent)
        names = [f.name for f in ch.sent[0]["embed"].fields] if ch.sent else []
        order_ok = (len(names) == 5 and "[기한 경과]" in names[0] and "[예약 지남]" in names[1] and "[예약 오늘]" in names[2]
                    and "[예약 임박]" in names[3] and "[임박]" in names[4] and "[예약" not in names[4])
        check("레벨 높은 순(overdue → today → upcoming), 같은 레벨은 남은 일수 오름차순", order_ok, names)
        text = json.dumps(ch.sent[0]["embed"].to_dict(), ensure_ascii=False)
        check("예약 제목에 별명·종류가 들어감", "[예약 지남] @everyone 아반떼 · 부품교체" in text and "[예약 오늘]" in text, text)
        check("메시지에 차량번호·메모·장소·비용(기록·예약 모두) 없음", not any(x in text for x in (
            "99허9999", "비밀메모", "비밀장소", "12345", "12,345", "77777", "77,777")), text)
        check("지남 예약에만 '완료 처리하세요' 안내", text.count("처리하세요") == 1, text.count("처리하세요"))
        check("allowed_mentions 가 AllowedMentions.none()", ch.sent[0]["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict())
        check("회차에 overdue 가 있으면 임베드 색 빨강", ch.sent[0]["embed"].color.value == 0xE74C3C, ch.sent[0]["embed"].color)
        state = ca.load_alert_state()
        check("전송한 예약만 상태에 기록(키 = plan:<id>|<date>|, 레벨 이름 저장)",
              state["sent"].get(f"plan:{p_up['id']}|2026-11-29|", {}).get("level") == "upcoming"
              and state["sent"].get(f"plan:{p_td['id']}|2026-11-27|", {}).get("level") == "today"
              and state["sent"].get(f"plan:{p_od['id']}|2026-11-26|", {}).get("level") == "overdue", state)
        run_cycle(cl, datetime(2026, 11, 27, 10, 0))
        check("같은 날 재실행 → 중복 없음", len(ch.sent) == 1)
        run_cycle(cl, datetime(2026, 11, 28, 9, 0))
        check("다음 날: 예약 upcoming → d1, today → overdue 로 단계가 올라간 2건만 전송(기존 항목은 재전송 없음)",
              len(ch.sent) == 2 and len(ch.sent[1]["embed"].fields) == 2, [len(m["embed"].fields) for m in ch.sent])
        n2 = [f.name for f in ch.sent[1]["embed"].fields] if len(ch.sent) > 1 else []
        check("다음 날 필드: [예약 지남] 다음 [예약 내일]", len(n2) == 2 and "[예약 지남]" in n2[0] and "[예약 내일]" in n2[1], n2)
        run_cycle(cl, datetime(2026, 11, 28, 10, 0))
        check("그날 재실행 → 중복 없음", len(ch.sent) == 2)
        # 예약을 완료·삭제하면 다음 회차에 상태 키가 정리된다
        cm.complete_plan(p_od["id"], {}, datetime(2026, 11, 28, 9, 30))
        cm.delete_plan(p_up["id"], datetime(2026, 11, 28, 9, 30))
        run_cycle(cl, datetime(2026, 11, 28, 11, 0))
        left = set(ca.load_alert_state()["sent"])
        check("완료·삭제한 예약의 키는 정리되고 남은 예약 키만 유지", f"plan:{p_od['id']}|2026-11-26|" not in left
              and f"plan:{p_up['id']}|2026-11-29|" not in left and f"plan:{p_td['id']}|2026-11-27|" in left, left)
    # 손상 회차: plans 만 깨져도 예약 수집에서 CarStoreCorrupt → 회차 건너뜀(상태 정리 없음)
    before_state = json.dumps({"version": 1, "sent": {"keep|2026-01-01|": {"level": "overdue", "sent_on": "2026-11-01"}}})
    with open(ca.STATE_FILE, "w", encoding="utf-8") as f:
        f.write(before_state)
    good = open(cm.CARS_FILE, "rb").read()
    data = json.loads(good.decode("utf-8"))
    data["plans"] = 5     # plans 만 손상
    with open(cm.CARS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    ch6 = FakeChannel()
    with mock.patch.object(ca, "CAR_CHANNEL_ID", 4242):
        run_cycle(FakeClient(ch6), datetime(2026, 11, 28, 13, 0))
    check("plans 가 손상되면 회차 건너뜀(전송·상태 정리 없음)", ch6.sent == [] and open(ca.STATE_FILE, encoding="utf-8").read() == before_state)
    with open(cm.CARS_FILE, "wb") as f:
        f.write(good)


def test_s1_sync_excludes():
    print("\nT-S1. sync_s9 제외 목록")
    path = os.path.abspath(os.path.join(PROJECT_ROOT, "..", "sync_manager", "sync_s9.py"))
    spec = importlib.util.spec_from_file_location("sync_s9_under_test", path)
    s9 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s9)  # main() 은 __name__ 가드 뒤에 있어 import 만으로는 아무것도 실행되지 않는다
    names = ["data/cars.json", "data/cars.json.tmp", "data/cars.bak.json", "data/cars.bak.json.tmp",
             "data/car_alert_state.json", "data/car_alert_state.json.tmp"]
    check("제외 목록 6개 항목이 BASE_EXCLUDES 에 있음", all(n in s9.BASE_EXCLUDES for n in names), [n for n in names if n not in s9.BASE_EXCLUDES])
    check("matches_exclude 가 6개 모두 제외로 판정", all(s9.matches_exclude(n, s9.BASE_EXCLUDES) for n in names))
    check("대조: 다른 data 파일(예: data/other.txt, core/car_manager.py)은 제외되지 않음",
          not s9.matches_exclude("data/other.txt", s9.BASE_EXCLUDES) and not s9.matches_exclude("core/car_manager.py", s9.BASE_EXCLUDES)
          and not s9.matches_exclude("core/car_alerts.py", s9.BASE_EXCLUDES))
    tree = os.path.join(TMP_ROOT, "tree")
    os.makedirs(os.path.join(tree, "data"))
    os.makedirs(os.path.join(tree, "core"))
    for rel in names + ["data/keep.txt", "core/car_manager.py"]:
        with open(os.path.join(tree, *rel.split("/")), "w") as f:
            f.write("x")
    files = s9.get_local_files(tree, s9.BASE_EXCLUDES)
    check("get_local_files 결과에 cars/car_alert_state 파일 없음, 코드·다른 파일은 있음",
          not any("cars" in f or "car_alert_state" in f for f in files if f.startswith("data/")) and "core/car_manager.py" in files
          and "data/keep.txt" in files, sorted(files))
    # 원격 정리 보호(이중 방어선)와의 관계: data 폴더는 REMOTE_DELETE_PROTECT 로도 보호된다
    check("원격 정리 보호 목록(data 폴더)이 유지되고 있음", "data" in s9.REMOTE_DELETE_PROTECT)


def test_z_final():
    print("\nT-Z. 네트워크 / 운영 data/")
    after = _hash_tree(REAL_DATA_DIR) if os.path.isdir(REAL_DATA_DIR) else {}
    check("외부 네트워크 호출 0건(requests + 루프백 이외 소켓)", NET_CALLS == [], NET_CALLS)
    check(f"운영 data/ 해시 전후 동일 (파일 {len(DATA_BEFORE)}개)", after == DATA_BEFORE,
          [k for k in set(after) | set(DATA_BEFORE) if after.get(k) != DATA_BEFORE.get(k)])
    check("운영 data/ 에 cars.json·cars.bak.json·car_alert_state.json 이 생기지 않음(테스트 산출물 누수 없음)",
          not any(os.path.exists(os.path.join(REAL_DATA_DIR, n)) for n in ("cars.json", "cars.bak.json", "car_alert_state.json")))


def main():
    print("=" * 70)
    print(" 내 차 관리(/car) API·알림 검증 — 네트워크 차단, 임시 data 폴더")
    print("=" * 70)
    tests = [test_a1_unauth, test_a2_roundtrip, test_a3_body, test_a4_ids, test_a5_delete_reauth, test_a6_throttle,
             test_a7_shared_budget, test_a8_no_password_leak, test_a9_corrupt, test_a10_page,
             test_n1_select, test_n3_n4_cycle, test_n5_chunking, test_n6_n7,
             test_pa2_pa3_plans, test_pn1_levels, test_pn2_keys, test_pn3_cycle, test_s1_sync_excludes]
    global FAIL
    set_admin_password(PW)
    try:
        for fn in tests:
            try:
                new_throttle()
                fn()
            except Exception:
                FAIL += 1
                print(f"  [FAIL] {fn.__name__} 실행 중 예외")
                traceback.print_exc()
    finally:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
        shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    test_z_final()
    print("\n" + "=" * 70)
    print(f" 결과: {PASS}/{PASS + FAIL} 통과")
    print("=" * 70)
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
