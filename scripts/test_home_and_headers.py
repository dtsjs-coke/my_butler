"""
홈 요약·로그인 상태 API 권한, 응답 헤더, 오류 화면, 공통 화면 틀 검증. 임시 폴더만 쓰고 네트워크를 막습니다.

실행:  python scripts/test_home_and_headers.py
"""
import os
import re
import shutil
import socket
import sys
import tempfile
import traceback
from datetime import date, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False  # 테스트는 .env 를 읽지 않음
os.environ["BUTLER_API_TOKEN"] = "test-home-token"

import test_vwap_reliability as h  # noqa: E402  (VWAP DATA_DIR 임시화 + 운영 data/ 해시)

NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import config.config_manager as conf  # noqa: E402

TMP = tempfile.mkdtemp(prefix="home_headers_test_")
conf.QUEUE_FILE = os.path.join(TMP, "reservations.json")

import api.flask_app as fa  # noqa: E402
from core import backup_service, car_manager, card_manager, liquor_manager  # noqa: E402
from core.subscription import service as subscription_service  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

car_manager.CARS_FILE = os.path.join(TMP, "cars.json")
car_manager.BAK_FILE = os.path.join(TMP, "cars.bak.json")
card_manager.CARDS_FILE = os.path.join(TMP, "cards.json")
card_manager.BAK_FILE = os.path.join(TMP, "cards.bak.json")
subscription_service.SUBSCRIPTIONS_FILE = os.path.join(TMP, "subscriptions.yaml")
backup_service.STATE_FILE = os.path.join(TMP, "backup_state.json")
liquor_manager.LIQUOR_FILE = os.path.join(TMP, "liquor_purchases.json")
liquor_manager.BACKUP_FILE = os.path.join(TMP, "liquor_purchases.bak.json")
check = h.check


def _boom():
    raise RuntimeError("test")


fa.app.add_url_rule("/_test_boom", "test_boom", _boom)
fa.app.add_url_rule("/api/_test_boom", "test_api_boom", _boom)

TEMPLATES = os.path.join(PROJECT_ROOT, "api", "templates")


def anon():
    return fa.app.test_client()


def admin():
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return client


def seed():
    now = car_manager.now_kst()
    soon = (now.date() + timedelta(days=10)).isoformat()
    car = car_manager.add_car({"nickname": "시험차", "model": "m", "model_year": 2022, "odometer_km": 1000}, now)
    car_id = car["id"] if "id" in car else car["car"]["id"]
    car_manager.add_plan(car_id, {"date": soon, "category": "engine_oil"}, now)
    month = now.date() + timedelta(days=20)
    card_manager.add_card({"issuer": "시험사", "name": "시험카드", "last4": "0001",
                           "expiry_ym": f"{month:%Y-%m}"}, now)
    subscription_service.save_yaml(subscription_service.SUBSCRIPTIONS_FILE, {"subscriptions": {"u": [
        {"id": "1", "name": "곧끝남", "end_date": (date.today() + timedelta(days=5)).isoformat()},
        {"id": "2", "name": "한참남음", "end_date": (date.today() + timedelta(days=90)).isoformat()},
        {"id": "3", "name": "무기한", "end_date": "9999-12-31"}]}})


def test_permissions():
    print("\n1. 홈 요약 · 로그인 상태 권한")
    check("홈 요약 비로그인 401", anon().get("/api/home_summary").status_code == 401)
    check("홈 요약 API 토큰만 → 401", anon().get("/api/home_summary",
          headers={"X-Butler-Token": "test-home-token"}).status_code == 401)
    bad = anon()
    bad.set_cookie("vwap_session", "forged")
    check("위조 쿠키 → 401, logged_in false", bad.get("/api/home_summary").status_code == 401
          and bad.get("/api/session").get_json() == {"logged_in": False})
    check("/api/session 은 참/거짓만", anon().get("/api/session").get_json() == {"logged_in": False}
          and admin().get("/api/session").get_json() == {"logged_in": True})
    r = admin().get("/api/home_summary")
    data = r.get_json()
    check("로그인하면 네 항목", r.status_code == 200 and all(data[k]["ok"] for k in ("car", "card", "subscription", "bot")), data)
    check("차 예약 · 카드 만료 표시", [i["nickname"] for i in data["car"]["items"]] == ["시험차"]
          and [i["name"] for i in data["card"]["items"]] == ["시험카드"], (data["car"], data["card"]))
    check("구독은 30일 안만", [i["name"] for i in data["subscription"]["items"]] == ["곧끝남"], data["subscription"])
    check("봇은 실거래+가상 3개", [i["name"] for i in data["bot"]["items"]] == ["실거래", "가상 1", "가상 2", "가상 3"]
          and not any(i["running"] for i in data["bot"]["items"]), data["bot"])
    with mock.patch.object(car_manager, "collect_alert_items", side_effect=ValueError("x")):
        data = admin().get("/api/home_summary").get_json()
    check("한 항목이 실패해도 나머지는 옴", data["car"]["ok"] is False and data["card"]["ok"] and data["bot"]["ok"], data)
    def item(label, status, days):
        return {"kind": "schedule", "nickname": "차", "label": label, "due_date": None, "due_km": None,
                "remaining_days": days, "remaining_km": None, "status": status}
    with mock.patch.object(car_manager, "collect_alert_items", return_value=[item("km로 지남", "overdue", None), item("날짜로 지남", "overdue", -3)]), \
         mock.patch.object(car_manager, "collect_active_plans", return_value=[item(f"예약{n}", "upcoming", n) for n in range(1, 10)]):
        car = admin().get("/api/home_summary").get_json()["car"]
    check("차: 지난 점검이 맨 앞(주행거리로만 지난 것도), 외 N건에 숨지 않음", car["total"] == 11
          and [i["label"] for i in car["items"][:3]] == ["날짜로 지남", "km로 지남", "예약1"], car)


def test_headers():
    print("\n2. 응답 헤더 · 오류 화면")
    for path in ("/", "/news", "/trains", "/liquor", "/settlement", "/vwap/", "/api/session", "/api/home_summary", "/nope"):
        r = anon().get(path)
        hd = r.headers
        check(f"{path}: 보안 헤더 + no-store", hd.get("X-Content-Type-Options") == "nosniff"
              and hd.get("Referrer-Policy") == "same-origin" and hd.get("X-Frame-Options") == "DENY"
              and "object-src 'none'" in hd.get("Content-Security-Policy", "")
              and "base-uri 'self'" in hd.get("Content-Security-Policy", "")
              and hd.get("Cache-Control") == "no-store", (r.status_code, dict(hd)))
    vendor = sorted(n for n in os.listdir(os.path.join(PROJECT_ROOT, "api", "static", "vendor")) if n.endswith(".js"))
    for name in vendor:
        r = anon().get("/static/vendor/" + name)
        check(f"{name}: 1년 캐시 + nosniff", r.status_code == 200 and "max-age=31536000" in r.headers.get("Cache-Control", "")
              and r.headers.get("X-Content-Type-Options") == "nosniff", r.headers.get("Cache-Control"))
        r.close()
    r = anon().get("/nope")
    check("404 는 한글 화면", r.status_code == 404 and "페이지를 찾을 수 없습니다" in r.get_data(as_text=True))
    r = anon().get("/api/nope")
    check("API 404 는 JSON", r.status_code == 404 and r.get_json()["reason"] == "not_found")
    r = anon().get("/_test_boom")
    check("500 은 한글 화면", r.status_code == 500 and "처리 중 문제가 생겼습니다" in r.get_data(as_text=True))
    r = anon().get("/api/_test_boom")
    check("API 500 은 JSON", r.status_code == 500 and r.get_json()["reason"] == "server_error")


def test_templates():
    print("\n3. 화면 틀")
    allowed = ("https://cdnjs.cloudflare.com/", "https://s3.tradingview.com/")
    vendor_dir = os.path.join(PROJECT_ROOT, "api", "static", "vendor")
    external, missing = [], []
    for name in os.listdir(TEMPLATES):
        with open(os.path.join(TEMPLATES, name), encoding="utf-8") as f:
            source = f.read()
        external += [(name, src) for src in re.findall(r'<script[^>]*\ssrc="(https?://[^"]+)"', source)
                     if not src.startswith(allowed)]
        missing += [(name, v) for v in re.findall(r"filename='vendor/([^']+)'", source)
                    if not os.path.isfile(os.path.join(vendor_dir, v))]
    check("허용하지 않은 외부 스크립트 없음", not external, external)
    check("참조한 보관 파일이 모두 있음", not missing, missing)
    for name in ("base.html", "liquor.html", "trains.html", "index.html", "news.html"):
        with open(os.path.join(TEMPLATES, name), encoding="utf-8") as f:
            source = f.read()
        found = re.findall(r"(?<![\w.])(?:alert|confirm)\(", source)
        check(f"{name}: 브라우저 alert/confirm 없음", not found, found)

    pages = {"/": "홈", "/news": "뉴스", "/trains": "SRT 예약", "/settlement": "정산", "/liquor": "주류",
             "/car": "내 차", "/card": "카드"}
    for path, label in pages.items():
        html = (admin() if path in ("/car", "/card") else anon()).get(path).get_data(as_text=True)
        current = re.findall(r'<a href="([^"]+)" aria-current="page"', html)
        check(f"{path}: 제목 '{label}' + 현재 메뉴 강조", f"<title>{label} · Butler</title>" in html and current == [path], current)

    links = ["https://example.com/a", "javascript:alert(1)", " JavaScript:alert(1)", "data:text/html,x", None]
    with mock.patch.object(fa, "load_news", return_value=[{"title": "t", "keyword": "k", "link": v, "date": "2026-01-01 00:00:00"} for v in links]):
        html = anon().get("/news").get_data(as_text=True)
    check("뉴스 링크는 http(s)만", 'href="https://example.com/a"' in html and "javascript:alert" not in html.lower()
          and "data:text/html" not in html, re.findall(r'data-card-link="([^"]*)"', html))

    with mock.patch.object(fa, "SRT_ENABLED", False):
        html = anon().get("/trains").get_data(as_text=True)
    check("SRT 미운영: 안내만, 예약 폼 없음", "SRT 예약은 운영하지 않습니다" in html and 'id="dep-station"' not in html
          and "코레일+" in html and "미운영" in html)
    with mock.patch.object(fa, "SRT_ENABLED", True):
        html = anon().get("/trains").get_data(as_text=True)
    check("SRT 운영: 예약 폼", 'id="dep-station"' in html and "SRT 예약은 운영하지 않습니다" not in html
          and "Asia/Seoul" in html and "미운영</span>" not in html)


def main():
    seed()
    for fn in (test_permissions, test_headers, test_templates):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            traceback.print_exc()
    print("\n4. 안전")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print(f"\n 결과: {passed}/{len(h.RESULTS)} 통과")
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
