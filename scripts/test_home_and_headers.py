"""
홈 요약·로그인 상태 API 권한, 응답 헤더, 오류 화면, 공통 화면 틀 검증. 임시 폴더만 쓰고 네트워크를 막습니다.

실행:  python scripts/test_home_and_headers.py
"""
import io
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
from core.trading import status as trading_status  # noqa: E402
from core.trading.accounts import AccountStore  # noqa: E402
from core.trading.paper_runner import PaperHub  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

car_manager.CARS_FILE = os.path.join(TMP, "cars.json")
car_manager.BAK_FILE = os.path.join(TMP, "cars.bak.json")
card_manager.CARDS_FILE = os.path.join(TMP, "cards.json")
card_manager.BAK_FILE = os.path.join(TMP, "cards.bak.json")
subscription_service.SUBSCRIPTIONS_FILE = os.path.join(TMP, "subscriptions.yaml")
backup_service.STATE_FILE = os.path.join(TMP, "backup_state.json")
liquor_manager.LIQUOR_FILE = os.path.join(TMP, "liquor_purchases.json")
liquor_manager.BACKUP_FILE = os.path.join(TMP, "liquor_purchases.bak.json")
trading_status._hub = PaperHub(AccountStore(os.path.join(TMP, "trade_accounts")))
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
    check("계좌가 없고 멈춘 기록도 없으면 줄 없음", data["bot"]["items"] == [], data["bot"])
    from api import vwap_api
    from core.trading import status as trading_status
    halted = {**vwap_api.VwapConfigManager.load_config(), "real_auto_stop": {"at": "2026-12-23 23:10:00", "text": "하루 손실 한도에 닿음"}}
    with mock.patch.object(vwap_api.VwapConfigManager, "load_config", return_value=halted):
        items = admin().get("/api/home_summary").get_json()["bot"]["items"]
        with mock.patch.object(trading_status, "home_items", side_effect=OSError("x")):
            broken = admin().get("/api/home_summary").get_json()["bot"]["items"]
        with mock.patch.object(trading_status.get_live().store, "exists", return_value=True):
            replaced = admin().get("/api/home_summary").get_json()["bot"]["items"]
    check("새 실제 계좌가 없으면 예전 실거래가 멈춘 까닭 한 줄",
          [(i["name"], i["running"], i["auto_stopped"], i["reason"]) for i in items]
          == [("예전 실거래", False, True, "하루 손실 한도에 닿음")], items)
    check("새 계좌를 읽지 못해도 그 줄은 남음", [i["name"] for i in broken] == ["예전 실거래", "주식 계좌"], broken)
    check("새 실제 계좌가 있으면 예전 줄 없음", "예전 실거래" not in [i["name"] for i in replaced], replaced)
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


def test_class_names():
    print("\n2-2. 화면 코드")
    folder, bad = os.path.join(PROJECT_ROOT, "api"), []
    for base, _dirs, names in os.walk(folder):
        for name in names:
            if name.endswith((".html", ".js")) and "vendor" not in base:
                with open(os.path.join(base, name), encoding="utf-8") as f:
                    bad += [(name, m.group(0)) for m in re.finditer(r"classList\.(?:add|remove|toggle)\(\s*'[^']* [^']*'", f.read())]
    check("classList 에 빈칸이 든 이름을 넣지 않음(브라우저가 오류를 내고 그 뒤가 실행되지 않음)", not bad, bad)


def test_request_size():
    print("\n2-1. 요청 크기 상한")
    big = b'{"name": "' + b"x" * (1 << 20) + b'"}'
    r = admin().post("/api/liquor_purchases", data=big, content_type="application/json")
    check("큰 요청은 읽지 않고 413", r.status_code == 413 and (r.get_json(silent=True) or {}).get("reason") == "too_large", r.status_code)
    body = io.BytesIO(big)
    r = admin().post("/api/liquor_purchases", input_stream=body, content_type="application/json", headers={"Transfer-Encoding": "chunked"},
                     environ_overrides={"wsgi.input_terminated": True})
    check("길이를 알리지 않으면 1MB 까지만 읽고 거절", r.status_code == 400 and body.tell() == 1 << 20 < len(big), (r.status_code, body.tell()))

    def upload(size):
        content = ("날짜,이름\n" + "2026-01-01,a\n" * (size // 13)).encode()
        return admin().post("/api/liquor_purchases/import", data={"file": (io.BytesIO(content), "a.csv"), "dry_run": "true"})
    check("주류 파일은 2MB 까지 받음", upload(1_900_000).status_code in (200, 400))
    over = [upload(size) for size in (2_100_000, 4_000_000)]
    check("넘으면 파일이 크다고 답함", all(x.status_code == 413 and x.get_json()["reason"] == "file_too_large" for x in over), [x.status_code for x in over])


def test_stock_pages():
    print("\n2-1. 주식 화면의 주소와 바깥 주소 허용")

    def policy(response):
        return response.headers.get("Content-Security-Policy", "")

    for path in ("/vwap/paper", "/vwap/help", "/vwap/real", "/vwap/legacy"):
        r = anon().get(path)
        check(f"{path}: 비로그인은 로그인으로", r.status_code == 302
              and r.headers["Location"].endswith(f"/vwap/?next={path}"), str(r.headers.get("Location")))
    r = anon().get("/vwap/")
    check("/vwap/ 비로그인: 로그인 화면, 바깥 주소 없음", r.status_code == 200 and "https://" not in policy(r), policy(r))
    for path in ("/vwap/", "/vwap/paper", "/vwap/lab", "/vwap/help"):
        r = admin().get(path)
        check(f"{path}: 새 화면 200, 바깥 주소 없음", r.status_code == 200 and "https://" not in policy(r)
              and "s3.tradingview.com" not in r.get_data(as_text=True), policy(r))
        check(f"{path}: 왼쪽 메뉴 '자동매매' 강조",
              re.findall(r'<a href="([^"]+)" aria-current="page"', r.get_data(as_text=True)) == ["/vwap/"])
    r = admin().get("/vwap/legacy")
    check("/vwap/legacy: 로그인 뒤에는 새 실거래 화면으로", r.status_code == 302 and r.headers["Location"].endswith("/vwap/real")
          and "tradingview" not in policy(r), (r.status_code, r.headers.get("Location")))


def test_strict_scripts():
    print("\n2-2. 화면에 적힌 스크립트는 nonce 가 붙은 것만 실행")

    def policy(response):
        return response.headers.get("Content-Security-Policy", "")

    strict = [("/vwap/", anon())] + [(path, admin()) for path in sorted(fa.STRICT_SCRIPT_PAGES)]
    for path, client in strict:
        r = client.get(path)
        html, scripts = r.get_data(as_text=True), policy(r).split(";")[0]
        nonces = re.findall(r"'nonce-([^']+)'", scripts)
        check(f"{path}: unsafe-inline 없이 nonce 하나", r.status_code == 200 and "unsafe" not in scripts and len(nonces) == 1
              and len(nonces[0]) >= 20, scripts)
        bare = [t for t in re.findall(r"<script[^>]*>", html) if "src=" not in t and t != f'<script nonce="{nonces[0]}">']
        check(f"{path}: 적힌 스크립트에 모두 이 응답의 nonce", not bare and html.count("<script nonce=") >= 1, bare)
        found = re.findall(r"<[^<>]*\son[a-z]+\s*=\s*[\"'][^<>]*>|(?:href|src|action)=[\"']\s*javascript:", html, re.I)
        check(f"{path}: onclick 같은 속성 없음", not found, found[:3])
        check(f"{path}: 요청마다 다른 값", nonces[0] not in policy(client.get(path)))
    for name in os.listdir(os.path.join(PROJECT_ROOT, "api", "static", "trading")):
        if name.endswith(".js"):
            with open(os.path.join(PROJECT_ROOT, "api", "static", "trading", name), encoding="utf-8") as f:
                found = re.findall(r"\son[a-z]+\s*=\s*\\?[\"'][^\n]{0,40}|<script|setAttribute\(\s*[\"']on[a-z]+|javascript:", f.read())
            check(f"{name}: 화면에 코드를 적어 넣지 않음", not found, found[:3])
    for path, client in (("/", anon()), ("/news", anon()), ("/liquor", anon()), ("/car", admin()), ("/card", admin())):
        scripts = policy(client.get(path)).split(";")[0]        # nonce 가 함께 있으면 브라우저가 unsafe-inline 을 무시해 이 화면들이 멈춤
        check(f"{path}: 속성에 코드를 적는 화면은 그대로", "'unsafe-inline'" in scripts and "nonce" not in scripts, scripts)
    with open(os.path.join(TEMPLATES, "base.html"), encoding="utf-8") as f:
        source = f.read()
    used = set(re.findall(r'data-click="([^"]+)"', source))
    listed = set(re.findall(r"'(\w+)'", re.search(r"const CLICKS = \[([^\]]+)\]", source).group(1)))
    lost = [n for n in used if not re.search(rf"function {n}\(|window\.{n} = ", source)]
    check("누르는 이름이 모두 목록에 있고 함수도 있음", used and used == listed and not lost, (used ^ listed, lost))


def test_templates():
    print("\n3. 화면 틀")
    allowed = ("https://cdnjs.cloudflare.com/",)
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
    for fn in (test_permissions, test_headers, test_request_size, test_class_names, test_stock_pages, test_strict_scripts, test_templates):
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
