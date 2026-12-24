"""
VWAP 설정 범위 검사·봇 시작 거부·실행 중 방어·승률(ADR-0018) 검증 스크립트 — 네트워크/실제 Discord 전송/실주문 없이 실행됩니다.

검증 항목
  1. 값 검사 함수: 항목별 경계값, NaN/inf/빈 값/참거짓/글자, 형식(종목·시각·봉 주기), 기본 설정과 현재 운영 값 통과
  2. 설정 저장 API: 틀린 값 400 + 한글 이유, 한 항목이라도 틀리면 파일 그대로, 정상 저장, 파일 손상·쓰기 실패
  3. START API: 틀린 설정이면 모든 모드에서 거부(파일 그대로), '가동 중' 저장이 스레드 시작보다 먼저, 실패 시 되돌림
  4. 가동 중 설정이 틀려짐: 신규 매수 안 함·남은 매수 주문 정리, 보유 주식은 마지막 정상 설정으로 손절·매도, 알림 1회, 복귀
  5. 재시작 직후부터 틀린 설정: 안전 기본값으로 손절, 종목을 모르면 보류 + CRITICAL
  6. 상태 API 승률 = 이익 청산 / 전체 청산 (매수 기록 제외)
  7. 화면: 입력칸 범위가 서버 규칙과 같음, 확인창·이유 표시 코드 존재
  8. 네트워크 연결 시도 0회, 운영 data/ 해시 전후 동일

실행:  python scripts/test_vwap_config_guard.py
"""
import json
import logging
import os
import re
import shutil
import socket
import sys
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 운영 로그 파일(trading_bot_*.log)에 쓰지 않도록 모든 봇 로거를 먼저 등록
for _name in ["vwap_bot_virtual_1", "vwap_bot_virtual_2", "vwap_bot_virtual_3", "vwap_bot_real",
              "vwap_bot_virtual", "vwap_bot_virtual_shadow"]:
    _lg = logging.getLogger(_name)
    _lg.addHandler(logging.NullHandler())
    _lg.propagate = False
logging.getLogger("vwap_bot").setLevel(logging.CRITICAL + 1)

import test_vwap_reliability as h  # noqa: E402  (임시 DATA_DIR 패치 + 운영 data/ 해시 스냅샷 + Discord 전송 no-op)

for _name in ["vwap_bot_virtual_1", "vwap_bot_real"]:
    logging.getLogger(_name).setLevel(logging.CRITICAL + 1)

NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

from flask import Flask  # noqa: E402
import core.vwap.config_manager as cm  # noqa: E402
from core.vwap import bar_source, config_guard as cg  # noqa: E402
from core.vwap.bot import VWAPBot  # noqa: E402
from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

h.reset_data_dir()                      # 설정 파일 없음 → 아래 import 때 자동 복구되는 봇 없음
import api.vwap_api as va  # noqa: E402

check = h.check
MODES = ("REAL", "VIRTUAL_1", "VIRTUAL_2", "VIRTUAL_3")


def client():
    app = Flask(__name__)
    app.register_blueprint(va.vwap_bp, url_prefix="/vwap")
    c = app.test_client()
    c.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return c


def raw():
    with open(cm.CONFIG_PATH, "rb") as f:
        return f.read()


def file_config():
    return json.loads(raw())


def seed(**over):
    cfg = VwapConfigManager.get_default_config()
    cfg.update(over)
    VwapConfigManager.save_config(cfg)


def rejects(key, value):
    try:
        cg.check_value(key, value)
        return False
    except cg.ConfigValueError as e:
        return re.search(r"[가-힣]", str(e)) is not None


def accepts(key, value):
    try:
        cg.check_value(key, value)
        return True
    except cg.ConfigValueError:
        return False


# ---------------------------------------------------------------------------
def test_values():
    print("\n1. 값 검사 함수")
    # brief 의 표를 그대로 옮긴 기대값 (코드의 규칙 표를 가져다 쓰지 않음)
    ranges = {"n_percent": (0, 20), "m_percent": (0, 20), "x_percent": (0.1, 20), "k_percent": (0.1, 100),
              "max_daily_loss_limit": (0.1, 20), "initial_balance": (0, 10_000_000_000), "adx_period": (2, 200),
              "rsi_period": (2, 200), "adx_threshold": (0, 100), "rsi_threshold": (0, 100), "vwap_band_sigma": (0.1, 5)}
    for item, (lo, hi) in ranges.items():
        step = 1 if item.endswith("_period") else 0.01
        bad = [lo - step, hi + step, float("nan"), float("inf"), float("-inf"), "nan", "inf", "", "  ", None, True, "abc",
               [1], {"a": 1}, 10 ** 400]
        wrong = [f"{p}_{item}={v!r}"[:60] for p in ("real", "virtual", "virtual_1", "virtual_3") for v in bad
                 if not rejects(f"{p}_{item}", v)]
        ok = all(accepts(f"real_{item}", v) for v in (lo, hi, str(lo), str(hi)))
        check(f"{item}: {lo}~{hi} 경계 허용, 그 밖·NaN·inf·빈 값·글자 거부(접두사 무관)", ok and not wrong, wrong[:3])
    check("기간은 정수만", rejects("real_adx_period", 14.5) and cg.check_value("real_rsi_period", "14") == 14)
    check("공통 max_daily_loss_limit(접두사 없음)도 같은 범위", rejects("max_daily_loss_limit", 50) and accepts("max_daily_loss_limit", 5))

    check("봉 주기: 코드가 지원하는 값과 일치", set(cg.INTERVALS) == set(bar_source.SUPPORTED_INTERVALS)
          and rejects("real_interval", "1d") and rejects("real_interval", "2m"), bar_source.SUPPORTED_INTERVALS)
    check("시장: US/KR 만", cg.check_value("real_market", "us") == "US" and rejects("real_market", "JP"))
    good_t = ["AAPL", "BRK.B", "BF-B", "005930", "TSLL"]
    bad_t = ["", "../x", "A B", "A/B", "AAPL\n005930", "ㄱㄴ", "A" * 20, ".", "..", 5930]
    check("종목: 정상 형식 허용, 경로 문자·공백·한글 거부", all(accepts("real_ticker", t) for t in good_t)
          and all(rejects("real_ticker", t) for t in bad_t), [t for t in bad_t if not rejects("real_ticker", t)])
    check("종목은 앞뒤 공백 제거 + 대문자로 저장", cg.check_value("real_ticker", " aapl ") == "AAPL")
    check("시각: 시:분만, 한 자리는 0 채움", cg.check_value("real_reset_time", "9:5") == "09:05"
          and all(rejects("real_reset_time", t) for t in ("24:00", "22:60", "2230", "22:30:00", "", None)))
    check("거래 시작 시각은 빈 값 허용", cg.check_value("real_start_time", "") == "" and cg.check_value("real_start_time", None) == ""
          and rejects("real_start_time", "25:00"))

    cfg = VwapConfigManager.get_default_config()
    check("기본 설정은 모든 모드에서 문제 없음", all(cg.find_problems(cfg, m) == [] for m in MODES),
          [cg.find_problems(cfg, m) for m in MODES])
    cfg.update(real_n_percent=2.0, real_m_percent=2.0, real_x_percent=2.0, real_k_percent=70.0, real_max_daily_loss_limit=5.0,
               real_initial_balance=1000.0, real_interval="1m", real_market="US", real_reset_time="22:30")
    check("현재 운영 값(N2 M2 X2 K70 한도5 자본1000 1m US 22:30) 통과", cg.find_problems(cfg, "REAL") == [])
    cfg.update(real_x_percent=0, real_k_percent=float("nan"), virtual_1_x_percent=99)
    p = cg.find_problems(cfg, "REAL")
    check("문제는 모두 모아서, 다른 봇 문제는 섞지 않음", len(p) == 2 and "손절" in p[0] and "투자 비중" in p[1], p)


# ---------------------------------------------------------------------------
def test_save_api():
    print("\n2. 설정 저장 API")
    h.reset_data_dir()
    seed(real_x_percent=2.0)
    c = client()
    before = raw()
    r = c.post("/vwap/api/config", json={"real_n_percent": 1.5, "real_x_percent": 0, "real_k_percent": 700})
    b = r.get_json()
    check("틀린 항목 2개 → 400 invalid_value, 두 항목의 이유를 모두 한글로 안내", r.status_code == 400 and b["reason"] == "invalid_value"
          and "실거래 손절 비율(X%): 0.1~20%" in b["message"] and "실거래 투자 비중(K%): 0.1~100%" in b["message"]
          and "매수 이격률" not in b["message"], b)
    check("한 항목이라도 틀리면 아무것도 저장하지 않음", raw() == before)
    codes = [c.post("/vwap/api/config", data=body, content_type="application/json").status_code
             for body in ('{"real_x_percent": NaN}', '{"virtual_2_k_percent": Infinity}', '{"real_n_percent": 1e999}',
                          '{"max_daily_loss_limit": 90}', '{"real_ticker": "../x"}', '{"real_n_percent": null}', '[1]',
                          '{"replay_timeout_sec": "abc"}')]
    check("NaN·Infinity·1e999·공통 한도·종목 경로·null·배열·글자 → 모두 400, 파일 그대로", set(codes) == {400} and raw() == before, codes)

    r = c.post("/vwap/api/config", json={"real_ticker": "aapl", "real_x_percent": "2.5", "real_initial_balance": 0,
                                         "real_start_time": "", "real_adx_period": "20"})
    f = file_config()
    check("정상 값 저장(형 변환 포함), 자본금 0 유지", r.status_code == 200 and f["real_ticker"] == "AAPL" and f["real_x_percent"] == 2.5
          and f["real_initial_balance"] == 0 and f["real_adx_period"] == 20, r.get_json())

    with mock.patch.object(cm, "_write_json_atomic", side_effect=OSError("disk full")):
        r = c.post("/vwap/api/config", json={"real_x_percent": 3})
    check("파일 쓰기 실패 → 500 과 이유(성공으로 답하지 않음)", r.status_code == 500 and r.get_json()["reason"] == "save_failed")

    with open(cm.CONFIG_PATH, "w", encoding="utf-8") as fp:
        fp.write("{broken")
    r = c.post("/vwap/api/config", json={"real_x_percent": 3})
    check("손상된 설정 파일은 기본값으로 덮어쓰지 않음", r.status_code == 500 and raw() == b"{broken", r.status_code)
    check("설정 조회 응답에 내부 표시(_load_error) 없음", cg.LOAD_ERROR_KEY not in c.get("/vwap/api/config").get_json()["config"])


# ---------------------------------------------------------------------------
def test_start_api():
    print("\n3. START API")
    c = client()
    bots = {"REAL": va.real_bot, **va.virtual_bots}

    def start(mode):
        return c.post("/vwap/api/control", json={"action": "start", "mode": mode})

    started = []
    with mock.patch.object(VWAPBot, "start", lambda self: started.append(self.mode) or True):
        results = []
        for mode in MODES:
            h.reset_data_dir()
            seed(**{f"{mode.lower()}_x_percent": 0})
            before = raw()
            r = start(mode)
            b = r.get_json()
            results.append(r.status_code == 400 and b["reason"] == "invalid_config" and "손절 비율" in b["message"] and raw() == before)
        check("범위 밖 설정이면 REAL·가상 1~3 모두 400 + 이유, 스레드·파일 변화 없음", all(results) and not started, (results, started))
        h.reset_data_dir()
        seed(virtual_1_x_percent=0)
        check("다른 봇의 설정이 틀려도 이 봇은 시작됨", start("VIRTUAL_2").status_code == 200 and started == ["VIRTUAL_2"], started)

    h.reset_data_dir()
    record = {"reason_code": "DAILY_LOSS_STOP", "text": "손실 한도", "at": "2026-12-01 23:00:00"}
    seed(real_auto_stop=record)
    seen = []
    with mock.patch.object(VWAPBot, "start", lambda self: seen.append(file_config()["real_is_running"]) or True):
        r = start("REAL")
    check("'가동 중' 저장이 start() 보다 먼저 끝남 + 자동정지 기록 지움", r.status_code == 200 and seen == [True]
          and file_config()["real_auto_stop"] is None, seen)

    seed(real_auto_stop=record)
    with mock.patch.object(VWAPBot, "start", lambda self: False):
        r = start("REAL")
    f = file_config()
    check("start() 가 거부하면 저장을 원래대로 되돌림", r.get_json()["status"] == "failed" and f["real_is_running"] is False
          and f["real_auto_stop"] == record, f.get("real_auto_stop"))

    def boom(self):
        raise RuntimeError("can't start new thread")
    with mock.patch.object(VWAPBot, "start", boom):
        r = start("REAL")
    f = file_config()
    check("start() 예외 → 500 + 한글 이유, 저장 되돌림", r.status_code == 500 and "시작하지 못했습니다" in r.get_json()["message"]
          and f["real_is_running"] is False and f["real_auto_stop"] == record)

    with mock.patch.object(VwapConfigManager, "set_run_state", return_value=False), \
            mock.patch.object(VWAPBot, "start", lambda self: started.append("X") or True):
        r = start("REAL")
    check("'가동 중' 저장 실패 → 시작하지 않고 500", r.status_code == 500 and "X" not in started, r.status_code)

    before = raw()
    bots["REAL"].running = True
    try:
        r = start("REAL")
    finally:
        bots["REAL"].running = False
    check("이미 가동 중이면 파일을 건드리지 않음", r.get_json()["status"] == "failed" and "이미 실행 중" in r.get_json()["message"] and raw() == before)


# ---------------------------------------------------------------------------
def fake_broker(qty=0, last=100.0):
    fake = h.FakeTossBroker("test_id", "test_secret", "1")
    fake.balance = {"cash": 100000.0, "holdings": {"TEST": {"qty": qty, "entry_price": 100.0}} if qty else {}}
    fake.candles = h.make_candles([100.0] * 30 + [last])
    return fake


def running_bot(mode="REAL"):
    bot = VWAPBot(mode)
    bot.running = True
    bot._holdings_snapshot_ready = True
    bot.config_events = []
    orig = bot._emit

    def emit(etype, level, code, message, data=None, **k):
        if code == "CONFIG_INVALID" and etype == "CRITICAL":
            bot.config_events.append((etype, message))
        return orig(etype, level, code, message, data, **k)
    bot._emit = emit
    return bot


def test_running_guard():
    print("\n4. 가동 중 설정이 틀려짐")
    h.reset_data_dir()
    fake = fake_broker(last=99.0)
    with h.Patched(h.make_config("real"), fake) as p:
        bot = running_bot()
        bot._loop_step()
        check("전제: 정상 설정에서는 VWAP 아래에서 매수 주문", len(fake.placed) == 1 and fake.placed[0]["side"] == "BUY", fake.placed)
        order = {"order_id": "real_1", "ticker": "TEST", "side": "BUY", "price": fake.placed[0]["price"], "qty": fake.placed[0]["qty"]}
        fake.open_orders = [order]
        bad = dict(p.config, real_k_percent=700.0, real_x_percent=float("nan"))
        with h.Patched(bad, fake):
            bot._loop_step()
            st = bot.status_cache
            check("무보유: 새 매수 주문 없음, 남은 매수 주문 취소, 사유 CONFIG_INVALID", len(fake.placed) == 1 and fake.canceled == ["real_1"]
                  and st["signal"] == "WAIT" and st["reason_code"] == "CONFIG_INVALID" and "투자 비중" in st["reason_text"], st["reason_text"])
            fake.open_orders = []
            bot._loop_step()
            check("같은 문제가 이어져도 CRITICAL 알림은 1회", [e[0] for e in bot.config_events] == ["CRITICAL"], bot.config_events)
        bot._loop_step()
        check("값을 고치면 새 매수를 다시 시작", len(fake.placed) == 2 and bot.status_cache["reason_code"] == "BUY_ARMED",
              bot.status_cache["reason_code"])

    for name, change in (("손절 0%", {"real_x_percent": 0}), ("손절 NaN", {"real_x_percent": float("nan")}),
                         ("다른 종목 + 잘못된 비중", {"real_ticker": "OTHER", "real_k_percent": -1}),
                         ("설정 파일 읽기 실패", {cg.LOAD_ERROR_KEY: "JSONDecodeError", "real_ticker": "AAPL"})):
        h.reset_data_dir()
        fake = fake_broker(qty=10, last=99.5)
        good = h.make_config("real")
        with h.Patched(good, fake):
            bot = running_bot()
            bot._loop_step()
        n = len(fake.placed)
        fake.candles = h.make_candles([100.0] * 30 + [97.0])      # 손절가 98 아래
        fake.order_details[f"real_{fake._seq + 1}"] = h.detail("FILLED", 10, 96.9, side="SELL")
        with h.Patched(dict(good, **change), fake):
            bot._loop_step()
        new = fake.placed[n:]
        check(f"보유 중 '{name}' → 마지막 정상 설정(TEST, 손절 2%)으로 손절", len(new) == 1 and new[0]["ticker"] == "TEST"
              and new[0]["side"] == "SELL" and new[0]["order_type"] == "MARKET", new)

    h.reset_data_dir()
    fake = fake_broker(qty=10, last=100.5)
    good = h.make_config("real")
    with h.Patched(good, fake):
        bot = running_bot()
        bot._loop_step()
    fake.placed.clear()
    fake.open_orders = [{"order_id": "B1", "ticker": "TEST", "side": "BUY", "price": 99.0, "qty": 5}]
    with h.Patched(dict(good, real_n_percent=99), fake):
        bot._loop_step()
    st = bot.status_cache
    check("보유 중 매도 조건: 매도 주문은 그대로 내고, 남은 매수 주문은 취소, 화면 사유에 경고",
          [o["side"] for o in fake.placed] == ["SELL"] and fake.canceled == ["B1"] and "설정 값 오류로 신규 매수 중단" in st["reason_text"],
          (fake.placed, fake.canceled, st["reason_text"]))

    h.reset_data_dir()
    fake = fake_broker(last=99.0)
    with h.Patched(dict(h.make_config("virtual_1"), virtual_1_k_percent=0), fake):
        bot = running_bot("VIRTUAL_1")
        bot._loop_step()
    check("가상 봇도 같은 규칙(신규 매수 없음)", VwapConfigManager.load_trades("VIRTUAL_1") == []
          and bot.status_cache["reason_code"] == "CONFIG_INVALID", bot.status_cache["reason_code"])


def test_no_last_good():
    print("\n5. 재시작 직후부터 틀린 설정(마지막 정상 설정이 없음)")
    h.reset_data_dir()
    fake = fake_broker(qty=10, last=97.0)
    fake.order_details["real_1"] = h.detail("FILLED", 10, 96.9, side="SELL")
    with h.Patched(dict(h.make_config("real"), real_x_percent=0, real_market="??", real_interval="9m"), fake):
        bot = running_bot()
        bot._loop_step()
    check("틀린 항목만 안전 기본값(손절 2%)으로 바꿔 손절 유지", len(fake.placed) == 1 and fake.placed[0]["order_type"] == "MARKET"
          and "안전 기본값" in bot.config_events[0][1], (fake.placed, bot.config_events))
    fixed = cg.fallback_config({"real_ticker": "005930", "real_market": "??"}, "REAL")
    check("시장 구분이 틀리면 종목 코드로 추정", fixed["real_market"] == "KR" and cg.find_problems(fixed, "REAL") == [], cg.find_problems(fixed, "REAL"))

    for name, change in (("종목 오류", {"real_ticker": "???"}), ("설정 파일 읽기 실패", {cg.LOAD_ERROR_KEY: "JSONDecodeError"})):
        h.reset_data_dir()
        fake = fake_broker(qty=10, last=97.0)
        with h.Patched(dict(h.make_config("real"), **change), fake):
            bot = running_bot()
            bot._loop_step()
        check(f"{name} → 주문 없이 보류 + CRITICAL(직접 확인 안내)", not fake.placed and bot.config_events
              and bot.config_events[0][0] == "CRITICAL" and "토스 앱" in bot.config_events[0][1]
              and bot.status_cache["reason_code"] == "CONFIG_INVALID", bot.config_events)


# ---------------------------------------------------------------------------
def test_win_rate():
    print("\n6. 상태 API 승률")
    h.reset_data_dir()
    seed()

    def rec(side, pnl):
        return {"trade_id": "t", "timestamp": "2026-10-05 09:00:00", "ticker": "TEST", "side": side, "price": 100.0, "qty": 1,
                "pnl": pnl, "roi": 0.0}
    VwapConfigManager.save_trades([rec("BUY", 0.0), rec("SELL", 5.0), rec("BUY", 0.0), rec("STOP_LOSS", -3.0),
                                   rec("BUY", 0.0), rec("SELL", 1.0), rec("BUY", 0.0)], "REAL")
    VwapConfigManager.save_trades([rec("BUY", 0.0), rec("SELL", 5.0)], "VIRTUAL_1")
    VwapConfigManager.save_trades([rec("BUY", 0.0), rec("STOP_LOSS", -5.0)], "VIRTUAL_2")
    VwapConfigManager.save_trades([rec("BUY", 0.0)], "VIRTUAL_3")
    with mock.patch.object(va, "TossBroker", h.FakeTossBroker):   # 시세·잔고 조회가 외부로 나가지 않게
        body = client().get("/vwap/api/status").get_json()
    m = body["metrics"]
    pick = lambda d: (d["win_rate"], d["closed_trades"], d["total_trades"])  # noqa: E731
    check("REAL: 청산 3건 중 2건 이익 = 66.67%, total_trades(체결 7) 의미 유지", pick(m["real"]) == (66.67, 3, 7), pick(m["real"]))
    text = json.dumps(m)
    check("가상 합산: 청산 2건 중 1건 = 50%", any(isinstance(v, dict) and v.get("win_rate") == 50.0 and v.get("closed_trades") == 2
                                          and v.get("total_trades") == 5 for v in m.values()), text[:200])
    flat = json.dumps(body)
    check("청산이 없는 봇은 0% (나누기 오류 없음)", '"closed_trades": 0' in flat.replace('":0', '": 0'))


def test_unclean_and_status():
    print("\n6-2. 공백·소문자가 섞인 값, 깨진 값의 상태 API")
    cfg = VwapConfigManager.get_default_config()
    cfg.update(real_market="us ", real_interval="1m ", real_ticker=" aapl")
    p = cg.find_problems(cfg, "REAL")
    check("공백·소문자가 섞인 시장·봉 주기·종목은 문제로 보고", len(p) == 3, p)
    fixed = cg.fallback_config(cfg, "REAL")
    check("안전 기본값 설정에서는 정리한 값을 써서 손절 유지", fixed is not None and fixed["real_ticker"] == "AAPL"
          and fixed["real_market"] == "US" and fixed["real_interval"] == "1m" and cg.find_problems(fixed, "REAL") == [], fixed)

    h.reset_data_dir()
    broken = VwapConfigManager.get_default_config()
    broken.update(virtual_1_initial_balance="abc", real_initial_balance=float("nan"), virtual_2_initial_balance=[1],
                  virtual_3_ticker=float("nan"), real_ticker=["x"])
    with open(cm.CONFIG_PATH, "w", encoding="utf-8") as fp:
        json.dump(broken, fp)
    with mock.patch.object(va, "TossBroker", h.FakeTossBroker):
        r = client().get("/vwap/api/status")
    text = r.get_data(as_text=True)
    check("깨진 값이 있어도 상태 API 200, 응답에 NaN 없음", r.status_code == 200 and "NaN" not in text, (r.status_code, text[:200]))
    body = r.get_json() or {}
    reasons = [(body.get("virtual_bots") or {}).get("VIRTUAL_1", {}).get("reason_text", ""),
               (body.get("real_bot") or {}).get("reason_text", "")]
    check("정지 상태 사유에 설정 값 오류 표시", all("설정 값 오류" in t for t in reasons), reasons)


def test_dashboard():
    print("\n7. 화면")
    with open(os.path.join(PROJECT_ROOT, "api", "templates", "vwap_dashboard.html"), encoding="utf-8") as f:
        html = f.read()
    fields = {"k_percent": "k_percent", "n_percent": "n_percent", "m_percent": "m_percent", "x_percent": "x_percent",
              "max_daily_loss": "max_daily_loss_limit", "initial_balance": "initial_balance", "adx_th": "adx_threshold",
              "rsi_th": "rsi_threshold"}
    wrong = []
    for form in ("v", "r"):
        for field, item in fields.items():
            tag = re.search(rf'<input[^>]*id="cfg_{form}_{field}"[^>]*>', html).group(0)
            lo, hi = (float(re.search(rf'{a}="([^"]+)"', tag).group(1)) for a in ("min", "max"))
            if (lo, hi) != tuple(map(float, cg.NUMBER_RULES[item][:2])):
                wrong.append((form, field, lo, hi))
    check("입력칸 min/max 가 서버 규칙과 같음", not wrong, wrong)
    check("0 을 기본값으로 바꾸는 코드 없음(자본금 0 유지)", not re.search(r"(initial_balance|_percent|_limit|_threshold)`?\]? \|\| \d", html))
    need = ["실제 돈으로 매매합니다", "보유 주식은 자동으로 팔리지 않습니다", "실거래 봇이 지금 가동 중입니다", "sec_current_password",
            "sec_new_admin_password2", "승률 (청산 횟수)", "CONFIG_INVALID"]
    check("확인창·비밀번호 칸·승률·사유 코드 문구 존재, 옛 실패 문구 제거", all(s in html for s in need) and "제어 명령 실패" not in html
          and "(체결수)" not in html, [s for s in need if s not in html])


def main():
    print("=" * 70)
    print(" VWAP 설정 범위 검사·시작 거부·실행 중 방어·승률(ADR-0018) 검증 (임시 DATA_DIR: %s)" % h.TMP_DIR)
    print("=" * 70)
    for fn in (test_values, test_save_api, test_start_api, test_running_guard, test_no_last_good, test_win_rate, test_unclean_and_status, test_dashboard):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            print(f"  [FAIL] {fn.__name__} 실행 중 예외")
            traceback.print_exc()
    print("\n8. 안전")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음(해시 동일)", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print("\n" + "=" * 70)
    print(f" 결과: {passed}/{len(h.RESULTS)} 통과")
    print("=" * 70)
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
