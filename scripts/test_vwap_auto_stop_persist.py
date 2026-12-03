"""
VWAP 봇 자동정지 영속화(ADR-0016) 검증 스크립트 — 네트워크/실제 Discord 전송/실주문 없이 실행됩니다.

배경: 손실 한도 패닉으로 봇이 스스로 멈춰도 data/vwap_config.json 의 <mode>_is_running 이 true 로 남아,
      서버 재시작(restore_active_bots) 때 실매매가 자동으로 다시 켜질 수 있었습니다.

검증 항목
  1. REAL 손실 한도 패닉 → real_is_running=False + real_auto_stop 기록, 청산 주문보다 먼저 저장, 다른 키 보존
  2. VIRTUAL_2 손실 한도 패닉 → virtual_2 만 바뀌고 REAL/다른 가상 봇 상태는 그대로
  3. restore_active_bots — 정상 복구 / 자동정지 기록이 있으면 복구 안 함(플래그가 어긋나도) / 정지 사유 표시
  4. 패닉 → 서버 재시작(restore) 연계: 다시 켜지지 않음
  5. POST /api/control START·STOP — 실행 상태 두 키만 저장, START 는 자동정지 기록을 지움
  6. POST /api/config — 오래된 설정 사본으로 저장해도 파일의 실행 상태(자동정지)를 덮어쓰지 않음
  7. set_run_state 경계 — 허용 밖 mode / 손상 파일 / 파일 없음 / 동시 쓰기
  8. 섀도우 봇은 운영 설정 파일에 쓰지 않음
  9. 저장 실패 시에도 봇은 정지하고 CRITICAL 알림
 10. 네트워크 연결 시도 0회, 운영 data/ 해시 전후 동일

실행:  python scripts/test_vwap_auto_stop_persist.py
"""
import os
import sys
import json
import socket
import logging
import threading
import traceback

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# 운영 로그 파일(trading_bot_*.log)에 쓰지 않도록 모든 봇 로거를 먼저 등록
for _name in ["vwap_bot_virtual_1", "vwap_bot_virtual_2", "vwap_bot_virtual_3", "vwap_bot_real",
              "vwap_bot_virtual", "vwap_bot_virtual_shadow"]:
    _lg = logging.getLogger(_name)
    _lg.setLevel(logging.WARNING)
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("      [bot-log] %(levelname)s %(message)s"))
    _lg.addHandler(_h)
    _lg.propagate = False
logging.getLogger("vwap_bot").setLevel(logging.CRITICAL)

# 1단계 테스트 하네스: import 시 운영 data/ 해시 스냅샷 + DATA_DIR/CONFIG_PATH 임시 폴더 패치 + Discord 전송 no-op
import test_vwap_reliability as h  # noqa: E402

# 네트워크 차단: 어떤 소켓 연결 시도도 실패시키고 횟수를 센다
NET_ATTEMPTS = []
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import core.vwap.config_manager as cm  # noqa: E402
from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.bot import VWAPBot  # noqa: E402
from core.vwap.shadow import ShadowBot  # noqa: E402

check = h.check
make_candles = h.make_candles
make_config = h.make_config
FakeTossBroker = h.FakeTossBroker
Patched = h.Patched
detail = h.detail


def read_file_config():
    with open(cm.CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def seed_config(**overrides):
    """임시 폴더에 설정 파일을 만든다(실제 save_config 경로 사용)."""
    cfg = VwapConfigManager.get_default_config()
    cfg.update(overrides)
    VwapConfigManager.save_config(cfg)
    return cfg


def run_real_panic(bot_cfg):
    """REAL 봇 손실 한도 패닉 재현(test_vwap_reliability 5번과 같은 시나리오). 시장가 주문 시점의 파일 상태를 기록."""
    fake = FakeTossBroker("test_id", "test_secret", "1")
    fake.balance = {"cash": 1_000_000.0, "holdings": {"TEST": {"qty": 10, "entry_price": 100.0}}}
    flag_at_market_order = []
    orig_place = fake.place_order

    def place_order(ticker, side, price, qty, order_type="LIMIT", client_order_id=None):
        if order_type == "MARKET":
            flag_at_market_order.append(read_file_config().get("real_is_running"))
        return orig_place(ticker, side, price, qty, order_type, client_order_id)

    fake.place_order = place_order
    with Patched(bot_cfg, fake):
        bot = VWAPBot("REAL")
        bot.running = True
        fake.candles = make_candles([100.0] * 31)
        bot._loop_step()
        alive_after_1 = bot.running
        fake.candles = make_candles([100.0] * 30 + [94.0])  # 봇 자본금 기준 -6% ≥ 한도 5%
        fake.order_details[f"real_{fake._seq + 1}"] = detail("FILLED", 10, 93.9, side="SELL")
        bot._loop_step()
    return bot, fake, alive_after_1, flag_at_market_order


# ---------------------------------------------------------------------------
def test_real_panic_persists():
    print("\n1. [REAL] 손실 한도 패닉 → 실행 상태 영속화")
    h.reset_data_dir()
    seed_config(real_is_running=True, virtual_1_is_running=True, real_ticker="TEST", real_n_percent=1.7)
    before = read_file_config()
    bot, fake, alive1, flag_at_market = run_real_panic(make_config("real", initial_balance=1000.0,
                                                                   max_daily_loss_limit=5.0, x_percent=50.0))
    after = read_file_config()
    rec = after.get("real_auto_stop") or {}
    check("주기1 정상 가동, 주기2 패닉으로 메모리상 정지", alive1 is True and bot.running is False)
    check("real_is_running 이 False 로 저장됨", after.get("real_is_running") is False, f"{after.get('real_is_running')!r}")
    check("real_auto_stop 기록(reason_code=DAILY_LOSS_STOP, text, at)",
          rec.get("reason_code") == "DAILY_LOSS_STOP" and "손실률" in str(rec.get("text")) and len(str(rec.get("at"))) == 19,
          f"{rec}")
    check("패닉 시장가 주문 시점에 이미 False 로 저장돼 있음(청산 중 프로세스가 죽어도 재개 안 됨)",
          flag_at_market == [False], f"{flag_at_market}")
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    check("다른 키는 그대로(바뀐 키는 real_is_running, real_auto_stop 뿐)",
          changed == ["real_auto_stop", "real_is_running"], f"{changed}")
    check("VIRTUAL_1 가동 플래그 보존", after.get("virtual_1_is_running") is True)
    check("메모리 정지 사유 문구 유지", "당일 손실 한도 초과로 자동 정지" in bot._stop_note, bot._stop_note[:60])


def test_virtual_panic_persists():
    print("\n2. [VIRTUAL_2] 손실 한도 패닉 → virtual_2 만 바뀜")
    h.reset_data_dir()
    seed_config(real_is_running=True, virtual_2_is_running=True, virtual_3_is_running=True)
    VwapConfigManager.save_trades([{"trade_id": "v_seed", "timestamp": "2026-10-05 09:00:00", "ticker": "TEST",
                                    "side": "BUY", "price": 100.0, "qty": 50, "pnl": 0.0, "roi": 0.0}], "VIRTUAL_2")
    fake = FakeTossBroker("test_id", "test_secret", "1")
    with Patched(make_config("virtual_2", initial_balance=10000.0, max_daily_loss_limit=5.0, x_percent=50.0), fake):
        bot = VWAPBot("VIRTUAL_2")
        bot.running = True
        fake.candles = make_candles([100.0] * 31)
        bot._loop_step()
        fake.candles = make_candles([100.0] * 30 + [88.0])
        bot._loop_step()
    after = read_file_config()
    check("가상 패닉: 봇 정지 + 실주문 0건", bot.running is False and len(fake.placed) == 0)
    check("virtual_2_is_running=False, virtual_2_auto_stop 기록",
          after.get("virtual_2_is_running") is False
          and (after.get("virtual_2_auto_stop") or {}).get("reason_code") == "DAILY_LOSS_STOP")
    check("REAL·VIRTUAL_3 상태는 그대로(True, 자동정지 기록 없음)",
          after.get("real_is_running") is True and after.get("virtual_3_is_running") is True
          and after.get("real_auto_stop") is None and after.get("virtual_3_auto_stop") is None)


# ---------------------------------------------------------------------------
# vwap_api 모듈: import 시 restore_active_bots 가 1회 실행되므로 start 를 기록용으로 바꾼 상태에서 불러온다
# ---------------------------------------------------------------------------
STARTED = []
_orig_start, _orig_stop = VWAPBot.start, VWAPBot.stop


def _fake_start(self):
    STARTED.append(self.mode)
    return True


def _fake_stop(self):
    return True


def load_vwap_api():
    h.reset_data_dir()  # 설정 파일 없음 → import 시 복구 대상 없음
    VWAPBot.start = _fake_start
    try:
        import api.vwap_api as vapi
    finally:
        VWAPBot.start = _orig_start
    return vapi


def run_restore(vapi):
    STARTED.clear()
    for b in list(vapi.virtual_bots.values()) + [vapi.real_bot]:
        b.running = False
        b._stop_note = ""
    VWAPBot.start = _fake_start
    try:
        vapi.restore_active_bots()
    finally:
        VWAPBot.start = _orig_start
    return list(STARTED)


def test_restore(vapi):
    print("\n3. restore_active_bots — 자동정지 기록이 있으면 복구하지 않음")
    rec = {"reason_code": "DAILY_LOSS_STOP", "text": "세션 기준자산 대비 손실률 6.00% ≥ 한도 5.00%",
           "at": "2026-11-20 21:37:00"}

    h.reset_data_dir()
    seed_config(real_is_running=True, virtual_1_is_running=True)
    started = run_restore(vapi)
    check("a) 기록 없음 + is_running=True → REAL·VIRTUAL_1 정상 복구(기존 동작 유지)",
          sorted(started) == ["REAL", "VIRTUAL_1"], f"{started}")

    h.reset_data_dir()
    seed_config(real_is_running=False, real_auto_stop=rec, virtual_3_is_running=True)
    started = run_restore(vapi)
    st = vapi.real_bot.get_status()
    check("b) 자동정지 후(False+기록) → REAL 복구 안 함, VIRTUAL_3 는 복구", started == ["VIRTUAL_3"], f"{started}")
    check("b) 대시보드 정지 사유에 자동정지 시각·사유 표시",
          st["reason_code"] == "BOT_STOPPED" and "2026-11-20 21:37:00" in st["reason_text"]
          and "손실률" in st["reason_text"] and "START" in st["reason_text"], st["reason_text"])

    h.reset_data_dir()
    seed_config(real_is_running=True, real_auto_stop=rec)
    started = run_restore(vapi)
    check("c) 플래그가 어긋남(True+기록) → 안전장치로 REAL 복구 안 함", started == [], f"{started}")


def test_panic_then_restart(vapi):
    print("\n4. 패닉 → 서버 재시작 연계")
    h.reset_data_dir()
    seed_config(real_is_running=True)
    run_real_panic(make_config("real", initial_balance=1000.0, max_daily_loss_limit=5.0, x_percent=50.0))
    started = run_restore(vapi)
    check("REAL 패닉 후 restore_active_bots → REAL 이 다시 켜지지 않음 (버그 재현 시나리오)", "REAL" not in started,
          f"{started}")
    check("재시작 후 정지 사유가 '자동 정지됨(...)' 으로 표시", vapi.real_bot._stop_note.startswith("자동 정지됨("),
          vapi.real_bot._stop_note[:40])


def _client(vapi):
    from flask import Flask
    from core.vwap.crypto import VwapCrypto
    app = Flask(__name__, template_folder=os.path.join(PROJECT_ROOT, "api", "templates"))
    app.register_blueprint(vapi.vwap_bp, url_prefix="/vwap")
    cli = app.test_client()
    cli.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return cli


def test_control_api(vapi):
    print("\n5. POST /api/control START·STOP")
    rec = {"reason_code": "DAILY_LOSS_STOP", "text": "x", "at": "2026-11-20 21:37:00"}
    h.reset_data_dir()
    seed_config(real_is_running=False, real_auto_stop=rec, real_ticker="KEEP", virtual_2_is_running=True)
    before = read_file_config()
    cli = _client(vapi)
    VWAPBot.start, VWAPBot.stop = _fake_start, _fake_stop
    try:
        r1 = cli.post("/vwap/api/control", json={"action": "start", "mode": "REAL"})
        a1 = read_file_config()
        r2 = cli.post("/vwap/api/control", json={"action": "stop", "mode": "REAL"})
        a2 = read_file_config()
    finally:
        VWAPBot.start, VWAPBot.stop = _orig_start, _orig_stop
    check("START 200 → real_is_running=True, 자동정지 기록 삭제",
          r1.status_code == 200 and a1.get("real_is_running") is True and a1.get("real_auto_stop") is None,
          f"{r1.status_code} {a1.get('real_is_running')} {a1.get('real_auto_stop')}")
    changed = sorted(k for k in set(before) | set(a1) if before.get(k) != a1.get(k))
    check("START 는 실행 상태 두 키만 바꿈(다른 설정·다른 봇 보존)",
          changed == ["real_auto_stop", "real_is_running"] and a1.get("virtual_2_is_running") is True, f"{changed}")
    check("STOP 200 → real_is_running=False, 기록 없음",
          r2.status_code == 200 and a2.get("real_is_running") is False and a2.get("real_auto_stop") is None)


def test_config_save_preserves_run_state(vapi):
    print("\n6. POST /api/config — 오래된 설정 사본이 자동정지를 덮어쓰지 않음")
    rec = {"reason_code": "DAILY_LOSS_STOP", "text": "x", "at": "2026-11-20 21:37:00"}
    h.reset_data_dir()
    seed_config(real_is_running=False, real_auto_stop=rec)
    # 경쟁 상황 재현: 설정 저장 요청이 load_config 로 읽은 사본은 패닉 '이전' 상태(가동 중)
    stale = VwapConfigManager.get_default_config()
    stale.update({"real_is_running": True, "real_auto_stop": None, "admin_password_hash": "x"})
    cli = _client(vapi)
    orig_load = VwapConfigManager.load_config
    VwapConfigManager.load_config = classmethod(lambda cls: dict(stale))
    try:
        r = cli.post("/vwap/api/config", json={"real_n_percent": 2.5})
    finally:
        VwapConfigManager.load_config = orig_load
    after = read_file_config()
    check("설정 저장 200 + 변경한 설정(real_n_percent=2.5) 반영",
          r.status_code == 200 and after.get("real_n_percent") == 2.5, f"{r.status_code} {r.get_json()}")
    check("파일의 real_is_running=False·자동정지 기록 유지(사본의 True 로 덮어쓰지 않음)",
          after.get("real_is_running") is False and after.get("real_auto_stop") == rec,
          f"{after.get('real_is_running')} {after.get('real_auto_stop')}")


def test_set_run_state_edges():
    print("\n7. set_run_state 경계")
    h.reset_data_dir()
    ok_new = VwapConfigManager.set_run_state("VIRTUAL_1", True)
    check("파일 없음 → 새로 만들고 저장", ok_new and read_file_config().get("virtual_1_is_running") is True)

    raw_before = open(cm.CONFIG_PATH, "rb").read()
    bad = [VwapConfigManager.set_run_state(m, False) for m in ("VIRTUAL_SHADOW", "VIRTUAL", "../x", "", None)]
    check("허용 밖 mode(섀도우·레거시·경로문자·빈값) → False, 파일 그대로",
          bad == [False] * 5 and open(cm.CONFIG_PATH, "rb").read() == raw_before, f"{bad}")

    with open(cm.CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write("{ 손상된 json")
    ok_bad = VwapConfigManager.set_run_state("REAL", False)
    check("손상 파일 → False, 덮어쓰지 않음", ok_bad is False and open(cm.CONFIG_PATH, encoding="utf-8").read() == "{ 손상된 json")

    h.reset_data_dir()
    seed_config()
    errors = []

    def worker(mode, n):
        try:
            for i in range(n):
                VwapConfigManager.set_run_state(mode, i % 2 == 0, auto_stop={"reason_code": "T", "text": str(i), "at": ""})
        except Exception as e:  # pragma: no cover
            errors.append(repr(e))

    def saver(n):
        try:
            for i in range(n):
                cfg = VwapConfigManager.get_default_config()
                cfg["real_ticker"] = f"T{i}"
                VwapConfigManager.save_config(cfg, preserve_run_state=True)
        except Exception as e:  # pragma: no cover
            errors.append(repr(e))

    ths = [threading.Thread(target=worker, args=(m, 21)) for m in cm.RUN_STATE_MODES] + \
          [threading.Thread(target=saver, args=(20,))]
    [t.start() for t in ths]
    [t.join() for t in ths]
    final = read_file_config()
    check("동시 쓰기(4개 봇 상태 + 설정 저장) → 예외 없음, 각 봇 마지막 값(True, text=20) 보존, 설정 반영",
          not errors and all(final.get(f"{m.lower()}_is_running") is True
                             and (final.get(f"{m.lower()}_auto_stop") or {}).get("text") == "20"
                             for m in cm.RUN_STATE_MODES) and final.get("real_ticker") == "T19",
          f"{errors} {[(m, final.get(m.lower() + '_is_running')) for m in cm.RUN_STATE_MODES]}")


def test_shadow_does_not_persist():
    print("\n8. 섀도우 봇은 운영 설정 파일에 쓰지 않음")
    h.reset_data_dir()
    seed_config(real_is_running=True)
    raw_before = open(cm.CONFIG_PATH, "rb").read()
    sb = ShadowBot()
    res = sb._persist_auto_stop("DAILY_LOSS_STOP", "섀도우 자체 손실한도")
    check("ShadowBot._persist_auto_stop → True(무동작), 파일 그대로",
          res is True and open(cm.CONFIG_PATH, "rb").read() == raw_before)


def test_persist_failure_alerts():
    print("\n9. 저장 실패 → 봇은 그대로 정지 + CRITICAL")
    h.reset_data_dir()
    VwapConfigManager.save_trades([{"trade_id": "v_seed", "timestamp": "2026-10-05 09:00:00", "ticker": "TEST",
                                    "side": "BUY", "price": 100.0, "qty": 50, "pnl": 0.0, "roi": 0.0}], "VIRTUAL_1")
    fake = FakeTossBroker("test_id", "test_secret", "1")
    orig_set = VwapConfigManager.set_run_state
    VwapConfigManager.set_run_state = classmethod(lambda cls, *a, **k: False)
    emitted = []
    try:
        with Patched(make_config("virtual_1", initial_balance=10000.0, max_daily_loss_limit=5.0, x_percent=50.0), fake):
            bot = VWAPBot("VIRTUAL_1")
            orig_emit = bot._emit
            bot._emit = lambda etype, *a, **k: (emitted.append((etype, a[1] if len(a) > 1 else "")), orig_emit(etype, *a, **k))[1]
            bot.running = True
            fake.candles = make_candles([100.0] * 31)
            bot._loop_step()
            fake.candles = make_candles([100.0] * 30 + [88.0])
            bot._loop_step()
    finally:
        VwapConfigManager.set_run_state = orig_set
    types = [e[0] for e in emitted]
    check("저장 실패여도 봇은 정지", bot.running is False)
    check("CRITICAL 이벤트(사유 DAILY_LOSS_STOP) 발생 + 이후 BOT_STOP 도 발생",
          ("CRITICAL", "DAILY_LOSS_STOP") in emitted and "BOT_STOP" in types, f"{types}")


def main():
    print("=" * 70)
    print(" VWAP 자동정지 영속화(ADR-0016) 검증 (네트워크 차단, 임시 DATA_DIR: %s)" % h.TMP_DIR)
    print("=" * 70)
    tests = [test_real_panic_persists, test_virtual_panic_persists, test_set_run_state_edges,
             test_shadow_does_not_persist, test_persist_failure_alerts]
    for fn in tests:
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            print(f"  [FAIL] {fn.__name__} 실행 중 예외")
            traceback.print_exc()
    try:
        vapi = load_vwap_api()
        for fn in [test_restore, test_panic_then_restart, test_control_api, test_config_save_preserves_run_state]:
            try:
                fn(vapi)
            except Exception:
                h.RESULTS.append((fn.__name__ + " (예외)", False))
                print(f"  [FAIL] {fn.__name__} 실행 중 예외")
                traceback.print_exc()
    except Exception:
        h.RESULTS.append(("api.vwap_api import (예외)", False))
        traceback.print_exc()

    print("\n10. 안전")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, f"{NET_ATTEMPTS[:3]}")
    import shutil
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 디렉터리 파일 변경 없음 (테스트 전후 해시 동일)",
          h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)

    passed = sum(1 for _, ok in h.RESULTS if ok)
    print("\n" + "=" * 70)
    print(f" 결과: {passed}/{len(h.RESULTS)} 통과")
    print("=" * 70)
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
