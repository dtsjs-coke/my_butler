"""
실거래 API(api/trading_real.py)와 옛 실거래 봇 차단 검증. 설계 9.2·9.4·12.3장.

진짜 LiveHub 에 가짜 토스(test_trading_live 의 것)를 붙이고 Flask test_client 로 API 를 부릅니다.
네트워크를 막고, 설정과 계좌는 임시 폴더를 씁니다.

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_real_api.py
"""
import copy
import json
import logging
import os
import re
import shutil
import sys
import threading
from unittest import mock

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPTS_DIR)
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, SCRIPTS_DIR)

import test_vwap_reliability  # noqa: E402,F401  설정·거래 DATA_DIR 을 임시 폴더로, Discord 전송 끄기
import core.vwap.config_manager as cm  # noqa: E402

cm.load_dotenv = lambda *a, **k: False
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False                 # flask_app 이 로컬 .env 를 올리지 않게
for _k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_ACCOUNT_SEQ", "VWAP_ADMIN_PASSWORD"):
    os.environ.pop(_k, None)
os.environ["BUTLER_API_TOKEN"] = "test-" + os.urandom(12).hex()

from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

PASSWORD = "test-pass-" + os.urandom(6).hex()

import test_trading_live as tl  # noqa: E402  가짜 토스와 한 벌(Live). 네트워크 차단도 여기서 켜집니다
from test_trading_engine import check, finish, make_raw  # noqa: E402
from core.trading import live_lease, live_preflight, status  # noqa: E402
from core.trading.accounts import AccountStore  # noqa: E402
from core.trading.config_schema import risk_increases, validate_config  # noqa: E402
from core.trading.live_orders import AID  # noqa: E402
from core.trading.live_runner import LOCK_TEXT  # noqa: E402
from core.trading.paper_runner import PaperHub  # noqa: E402

LOGS, ANSWERS = [], []


class _Capture(logging.Handler):
    def emit(self, record):
        LOGS.append(self.format(record))


logging.getLogger().addHandler(_Capture())
logging.getLogger("vwap_bot").addHandler(_Capture())


def write_config(**values):
    config = VwapConfigManager.get_default_config()
    config["admin_password_hash"] = VwapCrypto.hash_password(PASSWORD)
    config.update(values)
    VwapConfigManager.save_config(config)


write_config()
status._hub = PaperHub(AccountStore(os.path.join(tl.TEMP, "boot")), None, None)

import api.flask_app as fa  # noqa: E402
from api import login_throttle, trading_real, vwap_api  # noqa: E402

BASE = "/vwap/api/trading"
ORIGIN = {"Origin": "http://localhost"}
NEW_ROUTES = [("get", "/accounts/real"), ("get", "/accounts/real/ledger"), ("get", "/accounts/real/stats"),
              ("get", "/accounts/real/bars?symbol=AAA"), ("get", "/real/import"), ("get", "/real/preflight")]
NEW_POSTS = ["/accounts/real/config", "/accounts/real/run", "/accounts/real/sell", "/accounts/real/cash", "/accounts/real/reset",
             "/accounts/real/copy", "/accounts/real/archive", "/accounts/real/delete", "/real/create", "/real/orders/bt-x/resolve",
             "/real/orders/bt-x/settle", "/real/match", "/real/take-over"]


def client(login=True):
    c = fa.app.test_client()
    if login:
        c.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return c


def keep(response):
    ANSWERS.append(response.get_data(as_text=True) + str(response.headers))
    return response


def get(path):
    return keep(client().get(BASE + path))


def post(path, body=None):
    return keep(client().post(BASE + path, json=body or {}, headers=ORIGIN))


def data(response):
    return response.get_json()["data"]


def code(response):
    body = response.get_json() or {}
    return response.status_code, (body.get("error") or {}).get("code")


def use(w):
    """API 가 이 실행기를 보게 합니다. 비밀번호 시도 제한과 점검 결과는 새로 시작합니다."""
    status._hub = PaperHub(AccountStore(w.root, now=w.clock), w.data, w.notes, now=w.clock)
    status._live = w.hub
    live_lease.FOLDER = os.path.join(w.root, AID)
    write_config()
    vwap_api.login_throttle = login_throttle.LoginThrottle()
    trading_real._forget_preflight()
    return w


def fresh(market="US"):
    """실제 계좌가 아직 없는 한 벌."""
    w = tl.Live({"AAA": tl.dip()}, start=False, market=market)
    shutil.rmtree(os.path.join(w.root, AID))
    w.open_up()
    return use(w)


def run_state(w):
    return w.store.run_state(AID)


# ---------------------------------------------------------------- 시험
def test_guard():
    """로그인과 출처: 새 경로 전부"""
    use(tl.Live({"AAA": tl.dip()}, start=False))
    anon = client(login=False)
    bad = []
    for method, path in NEW_ROUTES + [("post", p) for p in NEW_POSTS]:
        kwargs = {"json": {}, "headers": ORIGIN} if method == "post" else {}
        if code(keep(getattr(anon, method)(BASE + path, **kwargs))) != (401, "LOGIN_REQUIRED"):
            bad.append(path)
    check("로그인하지 않으면 401", not bad, bad)
    bad = [p for p in NEW_POSTS for headers in ({}, {"Origin": "http://evil.example"})
           if keep(client().post(BASE + p, json={}, headers=headers)).status_code != 403]
    check("출처가 없거나 다르면 403", not bad, bad)
    check("화면: 로그인하지 않으면 실거래 화면을 주지 않음", anon.get("/vwap/real").status_code == 302)
    check("화면: 로그인하면 제목이 있는 자리 화면", "실거래" in client().get("/vwap/real").get_data(as_text=True))


def test_none_yet():
    """계좌를 만들기 전과 만들기"""
    w = fresh()
    os.remove(cm.CONFIG_PATH)                              # 옛 설정 파일이 없는 경우
    check("만들기 전에는 404", code(get("/accounts/real")) == (404, "NOT_FOUND") and code(get("/real/preflight")) == (404, "NOT_FOUND")
          and code(post("/accounts/real/run", {"action": "stop"})) == (404, "NOT_FOUND") and code(get("/events?account=real")) == (404, "NOT_FOUND"))
    check("만들기 전에는 목록에 없음", all(r["kind"] != "real" for r in data(get("/overview"))))
    found = data(get("/real/import"))
    check("옮길 것이 없음", found == {"exists": False, "available": False, "market": None, "config": None, "notes": []}, found)
    check("옮길 것이 없는데 옮기기는 422", code(post("/real/create", {"market": "US", "from_legacy": True})) == (422, "INVALID"))
    check("모르는 시장은 422", code(post("/real/create", {"market": "JP", "from_legacy": False})) == (422, "INVALID"))
    write_config(real_ticker="AAA", real_market="US", real_interval="5m", real_n_percent=1.2, real_m_percent=0.8, real_x_percent=3.0,
                 real_k_percent=25.0, real_initial_balance=1000)
    found = data(get("/real/import"))
    check("옮길 설정을 읽기만 함", found["available"] and found["market"] == "US" and found["config"]["symbols"] and not w.store.exists(), found)
    check("시장이 다르면 422", code(post("/real/create", {"market": "KR", "from_legacy": True})) == (422, "INVALID") and not w.store.exists())
    names = mock.Mock(**{"search_symbols.return_value": [{"symbol": "AAAB", "name": "다른 종목"}, {"symbol": "AAA", "name": "시험전자"}]})
    with mock.patch.object(trading_real, "get_market_data", return_value=names):
        check("옛 설정에 없는 종목 이름을 찾아 넣음", data(get("/real/import"))["config"]["symbols"] == [{"symbol": "AAA", "name": "시험전자"}])
        names.search_symbols.return_value = None
        check("이름을 찾지 못해도 옮길 수 있음", data(get("/real/import"))["config"]["symbols"] == [{"symbol": "AAA", "name": ""}])
    made = post("/real/create", {"market": "US", "from_legacy": True})
    snap = data(made)
    check("옮겨서 만들기 201, 꺼짐·기법 꺼짐·금액 빈칸(비밀번호 없음)", made.status_code == 201 and snap["draft"] and not snap["running"]
          and not any(m["on"] for m in snap["config"]["methods"].values()) and snap["config"]["real_limits"]["budget_total"] == 0, made.get_data(as_text=True)[:300])
    rows = [r for r in data(get("/overview")) if r["kind"] == "real"]
    check("목록 끝에 실제 계좌 한 줄(kind 로 구분)", len(rows) == 1 and data(get("/overview"))[-1]["id"] == AID, rows)
    empty = [get("/accounts/real/stats"), get("/accounts/real/ledger"), get("/events?account=real")]
    check("빈 계좌의 성과·장부·기록", all(r.status_code == 200 for r in empty), [code(r) for r in empty])
    check("빈 계좌의 차트는 500 이 아님", get("/accounts/real/bars?symbol=AAA").status_code in (404, 422))


def test_never():
    """실제 계좌에서 할 수 없는 일"""
    use(tl.Live({"AAA": tl.dip()}, start=False))
    for name in ("cash", "reset", "copy", "archive", "delete"):
        r = post(f"/accounts/real/{name}", {"anything": 1})
        check(f"{name} 은 422 안내", code(r) == (422, "INVALID") and "실제 계좌에서는 할 수 없는 일" in r.get_json()["error"]["message"], code(r))


def test_passwords():
    """비밀번호가 필요한 일: 없음·틀림·숫자·201자·여러 번"""
    w = use(tl.Live({"AAA": tl.dip()}, start=False))
    snap = data(get("/accounts/real"))
    risky = copy.deepcopy(snap["config"])
    risky["real_limits"]["budget_total"] += 100
    actions = {"설정 저장": ("/accounts/real/config", {"config": risky, "rev": risky["rev"]}),
               "켜기": ("/accounts/real/run", {"action": "start"}),
               "다시 사기": ("/accounts/real/run", {"action": "resume_buy"}),
               "답하기": ("/real/orders/bt-x/resolve", {"is_bot_order": True}),
               "끝내기": ("/real/orders/bt-x/settle", {}),
               "맞추기": ("/real/match", {"symbol": "AAA"}),
               "빼기": ("/real/take-over", {"symbol": "AAA"})}
    for name, (path, body) in actions.items():
        vwap_api.login_throttle = login_throttle.LoginThrottle()
        got = [code(post(path, body)), code(post(path, {**body, "password": ""}))]
        check(f"{name}: 비밀번호 없으면 403 PASSWORD_REQUIRED", got == [(403, "PASSWORD_REQUIRED")] * 2, got)
        got = [code(post(path, {**body, "password": value})) for value in ("wrong-" + name, 1234, "x" * 201)]
        check(f"{name}: 틀림·숫자·201자는 403 PASSWORD_WRONG", got == [(403, "PASSWORD_WRONG")] * 3, got)
        got = [code(post(path, {**body, "password": "wrong"})) for _ in range(2)]
        blocked = post(path, {**body, "password": PASSWORD})
        check(f"{name}: 숫자·긴 값도 세어 5번 틀리면 429 + Retry-After", code(blocked) == (429, "TOO_MANY_ATTEMPTS")
              and int(blocked.headers["Retry-After"]) > 0 and blocked.get_json()["error"]["retry_after"] > 0, (got, code(blocked)))
    check("그동안 아무것도 바뀌지 않음", not run_state(w).running and w.store.raw_config(AID)["rev"] == snap["config"]["rev"])


def _save(config, password=None):
    body = {"config": config, "rev": config["rev"]}
    if password is not None:
        body["password"] = password
    return post("/accounts/real/config", body)


def _changed(config, path, value):
    out = copy.deepcopy(config)
    at = out
    *parents, last = path.split(".")
    for key in parents:
        at = at[key]
    at[last] = value
    return out


def test_config_risk():
    """위험이 커지는 설정만 비밀번호, 줄이는 설정은 그냥 저장"""
    w = use(tl.Live({"AAA": tl.dip()}, start=False, limits__orders_per_hour=30))
    base = data(get("/accounts/real"))["config"]
    limits, real = base["limits"], base["real_limits"]
    riskier = {
        "종목 추가": _changed(base, "symbols", base["symbols"] + [{"symbol": "BBB", "name": ""}]),
        "판단 봉": _changed(base, "bar", "5m"),
        "기법 켜기": _changed(base, "methods.swing_repeat.on", True),
        "기법 값": _changed(base, "methods.vwap_reversion.params.n_pct", base["methods"]["vwap_reversion"]["params"]["n_pct"] + 0.1),
        "손절 넓히기": _changed(base, "guards.stop_loss.params.pct", base["guards"]["stop_loss"]["params"]["pct"] + 1),
        "종목 수": _changed(base, "limits.max_positions", limits["max_positions"] + 1),
        "종목당 비율": _changed(base, "limits.position_pct", limits["position_pct"] + 5),
        "하루 손실": _changed(base, "limits.daily_loss_pct", limits["daily_loss_pct"] + 1),
        "시간당 주문": _changed(base, "limits.orders_per_hour", limits["orders_per_hour"] + 1),
        "총액": _changed(base, "real_limits.budget_total", real["budget_total"] + 1),
        "1회 금액": _changed(base, "real_limits.max_order_amount", real["max_order_amount"] + 1),
        "내 종목도": _changed(base, "real_limits.allow_shared_symbols", not real["allow_shared_symbols"]),
    }
    old = validate_config(base)[0]
    for name, new in riskier.items():
        new_cfg, errors = validate_config(new)
        expected = [] if errors else risk_increases(old, new_cfg)
        if not expected:
            check(f"{name}: 시험 값이 위험이 커지는 값", False, errors)
            continue
        r = _save(new)
        fields = [f["message"] for f in (r.get_json().get("error") or {}).get("fields", [])]
        check(f"{name}: 403 과 까닭이 risk_increases 와 같음", code(r) == (403, "PASSWORD_REQUIRED") and fields == expected
              and all(f["path"] == "" for f in r.get_json()["error"]["fields"]), (code(r), fields, expected, errors))
    check("비밀번호 없이는 아무것도 저장하지 않음", w.store.raw_config(AID)["rev"] == base["rev"])
    r = _save(riskier["총액"], PASSWORD)
    check("비밀번호가 맞으면 저장하고 새 상태를 돌려줌", r.status_code == 200 and data(r)["config"]["rev"] == base["rev"] + 1
          and data(r)["config"]["real_limits"]["budget_total"] == real["budget_total"] + 1, code(r))
    check("같은 저장을 다시 누르면 409 (한 번만 저장)", code(_save(riskier["총액"], PASSWORD)) == (409, "REV_CONFLICT"))
    now = data(r)["config"]
    r = _save(_changed(now, "real_limits.budget_total", now["real_limits"]["budget_total"] - 100))
    check("총액 줄이기는 비밀번호 없이", r.status_code == 200, code(r))
    now = data(r)["config"]
    r = _save(_changed(now, "limits.max_positions", now["limits"]["max_positions"] - 1))
    check("종목 수 줄이기는 비밀번호 없이", r.status_code == 200, code(r))

    now = data(r)["config"]
    for i in range(7):
        bad = _save(_changed(now, "limits.max_positions", 0), "wrong")
    check("틀린 값은 비밀번호를 보기 전에 422 (시도 횟수를 쓰지 않음)", code(bad) == (422, "INVALID") and bad.get_json()["error"]["fields"], code(bad))
    check("설정이 아닌 모양은 422", code(post("/accounts/real/config", {"config": [], "rev": now["rev"]})) == (422, "INVALID")
          and code(post("/accounts/real/config", {"config": now, "rev": "1"})) == (422, "INVALID"))
    check("다 채운 설정을 다시 비우기: 한 번도 안 켠 계좌는 초안으로 저장됨",
          _save(_changed(now, "real_limits.budget_total", 0)).status_code == 200)


def test_config_draft():
    """초안: 초안→초안은 그냥, 초안→다 채움은 비밀번호"""
    w = fresh()
    post("/real/create", {"market": "US", "from_legacy": False})
    draft = data(get("/accounts/real"))["config"]
    r = _save(_changed(draft, "bar", "5m"))
    check("초안→초안은 비밀번호 없이", r.status_code == 200 and data(r)["draft"], code(r))
    draft = data(r)["config"]
    full = copy.deepcopy(draft)
    full["symbols"] = [{"symbol": "AAA", "name": ""}]
    full["real_limits"].update(budget_total=1000, max_order_amount=500)
    r = _save(full)
    said = " ".join(f["message"] for f in r.get_json()["error"]["fields"])
    check("초안→다 채움은 비밀번호, 맡길 금액을 보여 줌", code(r) == (403, "PASSWORD_REQUIRED") and "$1,000.00" in said and "$500.00" in said, (code(r), said))
    check("초안의 틀린 값도 비밀번호 앞에서 422", code(_save(_changed(draft, "limits.max_positions", 0))) == (422, "INVALID"))
    with_password = _save(full, PASSWORD)
    check("비밀번호가 맞으면 저장", with_password.status_code == 200 and not data(with_password)["draft"], code(with_password))

    now = data(with_password)["config"]
    w.store.save_config(AID, _changed(now, "name", "다른 창"), now["rev"], "시험")
    check("다른 창이 먼저 저장하면 409", code(_save(_changed(now, "name", "이 창"))) == (409, "REV_CONFLICT"))


def test_start():
    """켜기: 점검에서 막힘, 자동 정지 뒤 확인, 동시에 두 번, 옛 봇이 켜짐"""
    w = use(tl.Live({"AAA": tl.dip()}, start=False))
    start = {"action": "start", "password": PASSWORD}
    first = data(get("/real/preflight"))
    check("점검: 막는 것 없음", not first["blocked"] and first["items"] and first["checked_at"], first)
    w.server.cash = 0
    check("겹쳐 누르면 점검 결과를 기억", data(get("/real/preflight")) == first)
    w.client.configure("new-id", tl.SECRETS[1], tl.SECRETS[2])
    check("토스 키를 바꾸면 바로 다시 점검", data(get("/real/preflight"))["blocked"])
    w.client.configure(w.client_id, tl.SECRETS[1], tl.SECRETS[2])
    with mock.patch.object(trading_real, "_clock", lambda: trading_real.time.monotonic() + 6), \
            mock.patch.object(type(w.hub), "preflight", return_value=[]) as again:
        check("5초가 지나면 새로 점검", data(get("/real/preflight"))["items"] == [] and again.call_count == 1)
    trading_real._forget_preflight()
    r = post("/accounts/real/run", start)
    check("켤 때는 다시 점검해 막음 409", code(r) == (409, "PREFLIGHT_BLOCKED") and not run_state(w).running, code(r))
    after = data(get("/real/preflight"))
    check("켜기를 시도한 뒤에는 다시 점검", after["blocked"] and any(i["level"] == "block" for i in after["items"]), after)
    check("점검은 주문을 만들지 않음", not w.server.posts)
    w.server.cash = 1_000_000

    w.store.set_run_state(AID, auto_stop={"code": "CRASH", "text": "시험", "at": "2026-01-05 00:00:00"})
    check("자동 정지 뒤에는 확인 없이 못 켬", code(post("/accounts/real/run", start)) == (409, "AUTO_STOPPED"))
    check("acknowledge 는 참·거짓만", code(post("/accounts/real/run", {**start, "acknowledge": "yes"})) == (422, "INVALID"))

    write_config(real_is_running=True)
    r = post("/accounts/real/run", {**start, "acknowledge": True})
    check("옛 봇이 켜짐으로 저장돼 있으면 못 켬", r.status_code == 409 and not run_state(w).running, code(r))
    vwap_api.retire_old_bots()                                     # 사건은 use(w) 가 둔 시험 저장소에 적힙니다
    check("서버 시작 때의 정리로 옛 봇의 켜짐 표시가 꺼짐", not VwapConfigManager.load_config()["real_is_running"])

    runs, real_run = [], live_preflight.run
    live_preflight.run = lambda *a: runs.append(1) or real_run(*a)
    try:
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(post("/accounts/real/run", {**start, "acknowledge": True}).status_code))
                   for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        live_preflight.run = real_run
    check("동시에 두 번 눌러도 한 번만 켜짐", answers == [200, 200] and len(runs) == 1 and run_state(w).running, (answers, len(runs)))
    check("켜진 상태의 점검은 409", code(get("/real/preflight")) == (409, "RUNNING"))


def test_buttons():
    """켠 상태: 새로 사기 멈춤→다시, 한 종목 팔기, 모두 팔고 끄기, 끄기"""
    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    r = post("/accounts/real/run", {"action": "pause_buy"})
    check("새로 사기 멈춤(비밀번호 없음)", r.status_code == 200 and data(r)["run"]["buy_paused"], code(r))
    r = post("/accounts/real/run", {"action": "resume_buy", "password": PASSWORD})
    check("다시 사기(비밀번호)", r.status_code == 200 and not data(r)["run"]["buy_paused"], code(r))
    check("가지지 않은 종목 팔기는 404", code(post("/accounts/real/sell", {"symbol": "ZZZ"})) == (404, "NOT_FOUND"))
    check("종목 코드는 글자", code(post("/accounts/real/sell", {"symbol": 1})) == (422, "INVALID"))
    r = post("/accounts/real/sell", {"symbol": "AAA"})
    check("팔기(비밀번호 없음)", r.status_code == 200 and data(r)["run"]["sell_now"] == ["AAA"], code(r))
    post("/accounts/real/sell", {"symbol": "AAA"})
    w.until(w.clock.now + 60)
    check("매도 주문은 한 번만 나감", len(w.bot_orders("SELL")) == 1 and not w.held and not w.true() and not w.server.bad,
          (w.bot_orders("SELL"), w.held, w.server.bad))
    for name, path in (("장부", "/accounts/real/ledger"), ("성과", "/accounts/real/stats"), ("차트", "/accounts/real/bars?symbol=AAA&bar=1m"),
                       ("기록", "/events?account=real")):
        check(f"{name} 읽기", get(path).status_code == 200, code(get(path)))
    check("이미 쓰던 계좌는 다시 만들 수 없음", code(post("/real/create", {"market": "US", "from_legacy": False})) == (422, "INVALID"))
    check("목록에 없는 종목 차트는 404", code(get("/accounts/real/bars?symbol=ZZZ")) == (404, "NOT_FOUND"))
    check("장부에 산 것과 판 것", {"buy", "sell"} <= {e["type"] for e in data(get("/accounts/real/ledger"))["rows"]})
    r = post("/accounts/real/run", {"action": "stop"})
    check("끄기(비밀번호 없음), 두 번 눌러도 됨", r.status_code == 200 and not data(r)["run"]["running"]
          and post("/accounts/real/run", {"action": "stop"}).status_code == 200, code(r))
    check("꺼진 뒤의 팔기는 409", code(post("/accounts/real/sell", {"symbol": "AAA"})) in ((409, "STOPPED"), (404, "NOT_FOUND")))

    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    r = post("/accounts/real/run", {"action": "sell_all_stop"})
    check("모두 팔고 끄기(비밀번호 없음)", r.status_code == 200, code(r))
    w.until(w.clock.now + 120)
    check("다 팔고 꺼짐", w.bot_orders("SELL") and not w.true() and not run_state(w).running and not w.server.bad, (w.true(), run_state(w)))

    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    w.server.chaos = lambda method, path: "500"
    with open(os.path.join(w.root, AID, "config.json"), "w", encoding="utf-8") as f:
        f.write("{깨짐")
    w.store = w.hub.store
    r = post("/accounts/real/run", {"action": "stop"})
    check("토스가 답하지 않고 설정 파일이 깨져도 끄기는 됨", r.status_code == 200 and not data(r)["run"]["running"], (code(r), r.get_data(as_text=True)[:200]))


def _confirm(path, body):
    return post(path, {**body, "password": PASSWORD})


def test_resolve():
    """확인 안 된 주문에 답하기"""
    w = tl.Live({"AAA": tl.dip(low=99.5)})
    w.server.halted.add("AAA")
    tl._never_answers(w, True)
    w.at(20)
    use(w)
    asked = [o for o in data(get("/accounts/real"))["orders"] if o["state"] == "ask"]
    check("물어보는 주문이 상태에 보임", len(asked) == 1 and asked[0]["found"], asked)
    path = f"/real/orders/{asked[0]['id']}/resolve"
    check("모르는 번호는 404", code(_confirm("/real/orders/bt-none/resolve", {"is_bot_order": True})) == (404, "NOT_FOUND"))
    check("is_bot_order 는 참·거짓만", code(_confirm(path, {"is_bot_order": "yes"})) == (422, "INVALID"))
    check("비슷하지 않은 주문 번호는 422", code(_confirm(path, {"is_bot_order": True, "order_id": "T999999"})) == (422, "INVALID"))
    w.server.faults = []
    r = _confirm(path, {"is_bot_order": True, "order_id": asked[0]["found"][0]["order_id"]})
    check("답하면 새 상태", r.status_code == 200 and data(r)["id"] == AID, code(r))
    check("이미 끝난 것에 또 답하면 409 RESOLVED", code(_confirm(path, {"is_bot_order": True})) == (409, "RESOLVED"))


def test_settle():
    """토스가 모르는 주문 끝내기"""
    w = tl.Live({"AAA": tl.dip(low=99.8)})
    w.at(8)
    gone = w.server.open("bot")[0]
    del w.server.orders[gone["id"]]
    w.until(w.clock.now + 200)
    use(w)
    odd = [o for o in data(get("/accounts/real"))["orders"] if o["state"] == "odd"]
    check("끝낼 주문이 상태에 보임", len(odd) == 1, odd)
    path = f"/real/orders/{odd[0]['id']}/settle"
    check("모르는 번호는 404", code(_confirm("/real/orders/bt-none/settle", {})) == (404, "NOT_FOUND"))
    r = _confirm(path, {})
    check("끝내면 새 상태", r.status_code == 200 and not data(r)["orders"], code(r))
    check("또 끝내면 409 RESOLVED", code(_confirm(path, {})) == (409, "RESOLVED"))


def test_match_and_take_over():
    """수량 맞추기와 봇에서 빼기"""
    w = tl.Live({"AAA": tl.dip(then={8: 99.6})}, methods__vwap_reversion__params__m_pct=3.0)
    w.server.lag, w.server.sellable = 86400, lambda s: 0
    w.at(30)
    use(w)
    snap = data(get("/accounts/real"))
    check("수량이 어긋난 종목이 상태에 보임", "AAA" in snap["locks"], snap["locks"])
    r = _confirm("/real/match", {"symbol": "AAA"})
    check("맞추면 새 상태", r.status_code == 200 and "AAA" not in data(r)["locks"], (code(r), r.get_data(as_text=True)[:200]))
    r = _confirm("/real/match", {"symbol": "AAA"})
    check("맞춘 뒤 또 누르면 409 RESOLVED", code(r) == (409, "RESOLVED"), code(r))

    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    qty = w.true()["AAA"]
    check("모르는 종목은 404", code(_confirm("/real/take-over", {"symbol": "ZZZ"})) == (404, "NOT_FOUND"))
    r = _confirm("/real/take-over", {"symbol": "AAA"})
    check("빼면 기록에서 사라지고 주식은 그대로", r.status_code == 200 and not data(r)["holdings"] and w.true()["AAA"] == qty, code(r))
    check("또 빼면 404", code(_confirm("/real/take-over", {"symbol": "AAA"})) == (404, "NOT_FOUND"))
    post("/accounts/real/run", {"action": "stop"})
    r = _confirm("/real/take-over", {"symbol": "AAA"})
    check("꺼진 상태에서도 부를 수 있음(가진 것이 없으면 404)", code(r) == (404, "NOT_FOUND"), code(r))


def test_elsewhere():
    """다른 프로세스가 실거래를 돌리는 중: 바꾸는 요청은 모두 409"""
    w = use(tl.Live({"AAA": tl.dip()}, start=False))
    w.hub._elsewhere = True
    config = data(get("/accounts/real"))["config"]
    bodies = {"/accounts/real/config": {"config": config, "rev": config["rev"]}, "/accounts/real/run": {"action": "stop"},
              "/accounts/real/sell": {"symbol": "AAA"}, "/real/create": {"market": "US", "from_legacy": False},
              "/real/orders/bt-x/resolve": {"is_bot_order": True, "password": PASSWORD},
              "/real/orders/bt-x/settle": {"password": PASSWORD}, "/real/match": {"symbol": "AAA", "password": PASSWORD},
              "/real/take-over": {"symbol": "AAA", "password": PASSWORD}}
    got = {path: code(post(path, body)) for path, body in bodies.items()}
    check("모두 409 LEGACY_RUNNING", set(got.values()) == {(409, "LEGACY_RUNNING")}, got)
    guard = data(get("/accounts/real"))["protecting"]
    check("이 서버가 손절을 한다고 하지 않음", not guard["on"] and "다른 곳에서" in guard["text"], guard)


def test_toss_account():
    """토스 계좌 바꾸기: 봇이 켜져 있거나, 끝나지 않은 주문이나 산 종목이 남아 있으면 거절. 키만 바꾸는 것은 언제든 됨"""
    said = []

    def save(**values):
        r = keep(client().post("/vwap/api/config", json={**values, "current_password": PASSWORD}, headers=ORIGIN))
        said.append(str(r.get_json().get("message")))
        return r.status_code, r.get_json().get("reason")

    def saved():
        return VwapConfigManager.load_config().get("toss_account_seq")
    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    check("켜져 있으면 거절", save(toss_account_seq="acct-new-1") == (409, "live_running") and saved() != "acct-new-1", saved())
    check("키만 바꾸는 것은 됨", save(toss_client_id="key-new-1") == (200, None))
    check("같이 보내면 둘 다 저장하지 않음", save(toss_client_id="key-new-2", toss_account_seq="acct-new-1")[0] == 409
          and VwapConfigManager.load_config().get("toss_client_id") == "key-new-1")
    post("/accounts/real/run", {"action": "stop"})
    w.once()
    check("껐어도 봇이 산 종목이 남아 있으면 거절", w.held and not w.desk.orders and save(toss_account_seq="acct-new-1") == (409, "live_running")
          and "봇에서 빼기" in said[-1], said[-1])
    check("꺼진 채로 봇에서 빼기", _confirm("/real/take-over", {"symbol": "AAA"}).status_code == 200 and not w.held, w.held)
    check("산 종목이 없으면 됨", save(toss_account_seq="acct-new-1") == (200, None) and saved() == "acct-new-1", saved())
    w = use(tl.Live({"AAA": tl.dip()}))
    w.server.halted.add("AAA")
    w.at(8)
    waiting = [o.symbol for o in w.desk.orders.values()]
    w.server.chaos = lambda m, p: "500" if "/orders" in p else None
    post("/accounts/real/run", {"action": "stop"})
    check("껐어도 취소를 확인하지 못한 주문이 있으면 거절", waiting and w.desk.orders and save(toss_account_seq="acct-new-2") == (409, "live_running"), waiting)
    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    tl._other_account(w)                                    # 파일을 고치거나 백업을 되돌려 이미 다른 계좌로 바뀐 때
    w.once()
    check("이미 다른 계좌면 원래 계좌로 되돌리는 것은 됨", w.held and not w.store.run_state(AID).running and save(toss_account_seq="acct-back-1") == (200, None),
          (w.held, said[-1]))
    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    post("/accounts/real/run", {"action": "stop"})
    w.once()
    os.remove(w.store._path(AID, "owner.json"))
    check("적어 둔 표시를 잃어도 마지막 주문을 보낸 키면 산 종목이 있는 동안 거절", w.held and save(toss_account_seq="acct-new-4") == (409, "live_running"), said[-1])
    tl._other_account(w)
    check("어느 계좌의 기록인지 모르면 앞서 쓰던 계좌로 되돌리는 것은 됨", w.held and save(toss_account_seq="acct-back-2") == (200, None), said[-1])
    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    w.server.chaos = lambda m, p: "500" if p == "/api/v1/accounts" else None
    tl._my_account(w, "id-renewed")
    check("켜져 있고 새 키를 아직 확인하지 못했으면 거절", w.held and save(toss_account_seq="acct-new-6") == (409, "live_running"), said[-1])
    for how in ("표시가 있을 때", "표시를 잃었을 때"):
        w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
        if how == "표시를 잃었을 때":
            os.remove(w.store._path(AID, "owner.json"))
        tl._other_account(w)
        w.once()
        tl._my_account(w)
        w.client.configure(w.client_id, tl.SECRETS[1], "99")    # 원래 키로 되돌리면서 계좌 순번을 틀리게 저장함
        check(f"{how} 순번을 잘못 저장했으면 다른 순번으로는 거절", w.held and not w.store.run_state(AID).running
              and save(toss_account_seq="acct-new-7") == (409, "live_running"), said[-1])
        check(f"{how} 봇이 쓰던 키와 순번으로는 되돌릴 수 있음", save(toss_client_id=w.client_id, toss_account_seq=tl.SECRETS[2]) == (200, None), said[-1])
        w.reopen()                                              # 키를 지운 채 서버를 다시 켬
        w.client.configure("", "", "99")
        use(w)
        check(f"{how} 키를 지우고 서버를 다시 켰으면 다른 순번으로는 거절", w.held and save(toss_client_id="id-other", toss_account_seq="acct-new-9") == (409, "live_running"), said[-1])
        check(f"{how} 키를 지우고 서버를 다시 켰어도 봇이 쓰던 키와 순번으로는 되돌릴 수 있음",
              save(toss_client_id=w.client_id, toss_account_seq=tl.SECRETS[2]) == (200, None), said[-1])
    halted = tl.Live({"AAA": tl.dip()})
    halted.server.halted.add("AAA")
    halted.at(8)
    for how, w in (("산 종목", tl.bought(methods__vwap_reversion__params__m_pct=3.0)), ("걸린 주문", halted)):
        w.server.chaos = lambda m, p: "500" if "/orders" in p or p == "/api/v1/accounts" else None
        w.hub.stop_account()
        w.once()
        os.remove(w.store._path(AID, "owner.json"))
        w.reopen()                                              # 꺼진 채 서버를 막 켰고, 표시도 없고, 토스도 답하지 않음
        use(w)
        check(f"확인할 수 없어도 {how}이 남아 있으면 거절", bool(w.held if how == "산 종목" else w.desk.orders) and save(toss_account_seq="acct-new-8") == (409, "live_running"),
              (w.held, w.desk.orders, said[-1]))
    w = use(tl.bought(methods__vwap_reversion__params__m_pct=3.0))
    tl._my_account(w, "id-renewed")                         # 같은 계좌의 키를 새로 받음. 새 키로는 아직 주문한 적이 없음
    w.once()
    os.remove(w.store._path(AID, "owner.json"))
    check("키를 새로 받은 뒤 표시를 잃어도 켜져 있으면 거절", w.store.run_state(AID).running and w.held and w.desk.sent_with != w.client.mark[:16]
          and save(toss_account_seq="acct-new-5") == (409, "live_running"), said[-1])
    with mock.patch.object(status, "get_live", side_effect=RuntimeError("시험")):
        check("켜져 있는지 모르면 거절", save(toss_account_seq="acct-new-3") == (409, "live_running"))
    write_config()


def test_screen_words():
    """화면(real.js)이 보고 고르는 서버 문장. 문장을 바꾸면 화면의 단추와 안내가 사라짐"""
    with open(os.path.join(PROJECT_ROOT, "api", "static", "trading", "real.js"), encoding="utf-8") as f:
        screen = f.read()
    check("수량 맞추기 단추", "includes('수량을 맞춰')" in screen and [k for k, v in LOCK_TEXT.items() if "수량을 맞춰" in v] == ["MISMATCH"], LOCK_TEXT)
    check("주문 때문에 잠긴 종목", f"=== '{LOCK_TEXT['ORDER']}'" in screen, LOCK_TEXT["ORDER"])
    start = re.search(r"const OTHER_PROCESS = '([^']+)'", screen)
    check("다른 프로세스", start and live_lease.OTHER_PROCESS.startswith(start.group(1)), live_lease.OTHER_PROCESS)


def test_secrets():
    """모든 답과 로그에 비밀번호·계좌 번호·토큰이 없음"""
    said = "\n".join([*ANSWERS, *LOGS, *tl.LOGS])
    events = []
    for root, _dirs, files in os.walk(tl.TEMP):
        events += [open(os.path.join(root, f), encoding="utf-8", errors="replace").read() for f in files]
    said += "\n".join(events)
    found = [s for s in (PASSWORD, *tl.SECRETS) if s in said]
    check("비밀값이 없음", ANSWERS and not found, found)


if __name__ == "__main__":
    every = [f for name, f in list(globals().items()) if name.startswith("test_") and callable(f) and f.__module__ == "__main__"]
    try:
        result = finish(every)
    finally:
        shutil.rmtree(tl.TEMP, ignore_errors=True)
        shutil.rmtree(tl.paper.TEMP, ignore_errors=True)
    sys.exit(result)
