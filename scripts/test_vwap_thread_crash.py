"""
VWAP 봇 루프 스레드 비정상 종료 = 자동정지(ADR-0017) 검증 스크립트 — 네트워크/실제 Discord 전송/실주문 없이 실행됩니다.

배경: _run_loop 는 주기(_loop_step) 예외만 잡고 다음 주기에 재시도합니다. 그 밖(REAL 추적 주문 복원 _load_tracked,
      finally 의 _log_trade_file_warnings, 대기 루프 등)에서 예외가 나면 스레드는 죽는데 running=True 가 남아
      대시보드·상태 API 가 RUNNING(좀비)으로 보였고, 설정 파일 <mode>_is_running=true 라 재시작하면 다시 켜졌습니다.

검증 항목
  1. [REAL] _load_tracked 가 손상된 last_qty 로 실패 → 스레드 종료, running=False, real_is_running=False,
     real_auto_stop(THREAD_CRASH) 기록, 다른 키 보존, BOT_STOP(THREAD_CRASH) 이벤트, get_status 정지·사유 표시, 다시 START 가능
  2. [VIRTUAL_2] 루프 finally(_log_trade_file_warnings) 예외 → virtual_2 만 자동정지, 다른 봇 상태 그대로
  3. 세대 교체(stop → 즉시 start) 뒤 이전 세대 스레드가 예외로 끝남 → 오탐 없음(새 세대 가동 유지, 파일 변경 없음)
  4. 사용자 STOP 뒤 이전 세대 스레드가 예외로 끝남 → 자동정지로 취급 안 함(사용자 정지 사유 유지, 파일 변경 없음)
  5. 정상 stop → 스레드 정상 종료, 자동정지 기록 없음
  6. get_status 보조 안전장치 — running=True 인데 스레드가 이미 죽어 있으면 정지로 표시 + 영속화(1회만 알림),
     thread=None(섀도우·직접 호출)은 대상 아님
  7. 스레드 사망 → 서버 재시작(restore_active_bots) 연계: 다시 켜지지 않고 사유 표시
  8. 대시보드 START(api_control) 직후 스레드가 죽어도 자동정지 기록이 남음(저장 → start() 순서, ADR-0018).
     그래도 다른 저장이 기록을 덮어쓴 경우에는 다음 상태 조회가 한 번 되살림. 사용자가 다시 START 하면
     (저장과 start() 사이에 상태 조회가 끼어들어도) 되살리지 않음
  9. start() 안에서 스레드 생성 자체가 실패(can't start new thread) → 상태 조회가 정지로 처리
 10. 네트워크 연결 시도 0회, 운영 data/ 해시 전후 동일

실행:  python scripts/test_vwap_thread_crash.py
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
    _lg.setLevel(logging.CRITICAL + 1)   # 의도적으로 일으킨 예외의 traceback 은 화면에 찍지 않음
    _lg.addHandler(logging.NullHandler())
    _lg.propagate = False
logging.getLogger("vwap_bot").setLevel(logging.CRITICAL)

# 1단계 테스트 하네스: import 시 운영 data/ 해시 스냅샷 + DATA_DIR/CONFIG_PATH 임시 폴더 패치 + Discord 전송 no-op
import test_vwap_reliability as h  # noqa: E402

# 하네스가 virtual_1/real 로거에 붙인 화면 핸들러도 조용히
for _name in ["vwap_bot_virtual_1", "vwap_bot_real"]:
    logging.getLogger(_name).setLevel(logging.CRITICAL + 1)

# 네트워크 차단: 어떤 소켓 연결 시도도 실패시키고 횟수를 센다
NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import core.vwap.config_manager as cm  # noqa: E402
from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.bot import VWAPBot, THREAD_CRASH_REASON  # noqa: E402

check = h.check
WAIT = 5.0


def read_file_config():
    with open(cm.CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def raw_config():
    with open(cm.CONFIG_PATH, "rb") as f:
        return f.read()


def seed_config(**overrides):
    cfg = VwapConfigManager.get_default_config()
    cfg.update(overrides)
    VwapConfigManager.save_config(cfg)
    return cfg


def capture_emits(bot):
    """봇의 이벤트 발생을 기록(원래 처리도 그대로 수행 — 이벤트 파일은 임시 폴더, Discord 는 no-op)."""
    events = []
    orig = bot._emit

    def _emit(etype, level, reason_code, message, data=None, **k):
        events.append((etype, reason_code, (data or {}).get("by")))
        return orig(etype, level, reason_code, message, data, **k)

    bot._emit = _emit
    return events


def changed_keys(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


# ---------------------------------------------------------------------------
def test_real_load_tracked_crash():
    print("\n1. [REAL] 추적 주문 복원(_load_tracked) 실패로 스레드 사망 → 자동정지")
    h.reset_data_dir()
    seed_config(real_is_running=True, virtual_1_is_running=True, real_ticker="KEEP")
    # 실제 원인 재현: 추적 주문 파일의 last_qty 값이 숫자가 아님 → float() 실패
    VwapConfigManager.save_tracked_orders({"orders": {}, "last_qty": {"TEST": "abc"}}, "REAL")
    before = read_file_config()

    bot = VWAPBot("REAL")
    events = capture_emits(bot)
    steps = []
    bot._loop_step = lambda: steps.append(1)   # 여기까지 오면 안 됨(그리고 네트워크도 안 씀)
    started = bot.start()
    t = bot.thread
    t.join(WAIT)
    after = read_file_config()
    rec = after.get("real_auto_stop") or {}

    check("start 성공 후 스레드가 종료됨(주기 실행 0회)", started is True and not t.is_alive() and not steps,
          f"alive={t.is_alive()} steps={len(steps)}")
    check("메모리 running=False (좀비 아님)", bot.running is False)
    check("real_is_running=False 로 저장", after.get("real_is_running") is False, f"{after.get('real_is_running')!r}")
    check("real_auto_stop 기록(reason_code=THREAD_CRASH, 예외 이름 포함, at 19자)",
          rec.get("reason_code") == THREAD_CRASH_REASON == "THREAD_CRASH" and "ValueError" in str(rec.get("text"))
          and len(str(rec.get("at"))) == 19, f"{rec}")
    check("바뀐 키는 real_is_running, real_auto_stop 뿐(VIRTUAL_1 가동·설정 보존)",
          changed_keys(before, after) == ["real_auto_stop", "real_is_running"]
          and after.get("virtual_1_is_running") is True and after.get("real_ticker") == "KEEP",
          f"{changed_keys(before, after)}")
    check("BOT_STOP(THREAD_CRASH, by=thread_crash) 이벤트 1회",
          events.count(("BOT_STOP", "THREAD_CRASH", "thread_crash")) == 1, f"{events}")
    st = bot.get_status()
    check("get_status: is_running=False, BOT_STOPPED, 사유에 '비정상 종료'·예외 이름",
          st["is_running"] is False and st["reason_code"] == "BOT_STOPPED"
          and "비정상 종료" in st["reason_text"] and "ValueError" in st["reason_text"], st["reason_text"][:80])

    # 사용자가 원인을 고치고 다시 START 할 수 있어야 함('이미 가동 중'으로 막히지 않음)
    bot._load_tracked = lambda: None
    entered = threading.Event()
    bot._loop_step = entered.set
    VwapConfigManager.set_run_state("REAL", True, auto_stop=None)   # START API 와 같은 순서: 저장 → start()
    again = bot.start()
    t2 = bot.thread
    ran = entered.wait(WAIT)             # 첫 주기에 실제로 들어간 뒤에 멈춘다(스레드 시작 속도에 기대지 않음)
    alive2 = t2.is_alive()
    raw = raw_config()
    bot.stop()
    t2.join(WAIT)
    check("원인 해소 후 다시 START 가능 → 정상 가동 → STOP 으로 정상 종료",
          again is True and alive2 and not t2.is_alive() and ran, f"again={again} alive={alive2}")
    # 위에서 사망 기록은 정상 저장됐고 상태 조회도 그 문구를 쓰지 않았다 → start() 가 지우지 않으면 여기서 되살아난다
    st = bot.get_status()
    check("사망 → 기록 저장 → 다시 START → STOP → 상태 조회: 옛 사망 기록이 되살아나지 않음",
          raw_config() == raw and "비정상 종료" not in st["reason_text"], st["reason_text"][:80])


def test_virtual_finally_crash():
    print("\n2. [VIRTUAL_2] 루프 finally(_log_trade_file_warnings) 예외 → virtual_2 만 자동정지")
    h.reset_data_dir()
    seed_config(real_is_running=True, virtual_2_is_running=True, virtual_3_is_running=True)
    before = read_file_config()
    bot = VWAPBot("VIRTUAL_2")
    events = capture_emits(bot)
    bot._loop_step = lambda: None

    def boom():
        raise RuntimeError("경고 기록 실패(테스트)")

    bot._log_trade_file_warnings = boom
    bot.start()
    t = bot.thread
    t.join(WAIT)
    after = read_file_config()
    check("스레드 종료 + running=False", not t.is_alive() and bot.running is False)
    check("virtual_2_is_running=False + virtual_2_auto_stop(THREAD_CRASH, RuntimeError)",
          after.get("virtual_2_is_running") is False
          and (after.get("virtual_2_auto_stop") or {}).get("reason_code") == "THREAD_CRASH"
          and "RuntimeError" in str((after.get("virtual_2_auto_stop") or {}).get("text")))
    check("REAL·VIRTUAL_3 상태 그대로(바뀐 키는 virtual_2 두 개뿐)",
          changed_keys(before, after) == ["virtual_2_auto_stop", "virtual_2_is_running"], f"{changed_keys(before, after)}")
    check("BOT_STOP(THREAD_CRASH) 이벤트", ("BOT_STOP", "THREAD_CRASH", "thread_crash") in events, f"{events}")


def test_generation_swap_no_false_positive():
    print("\n3. stop → 즉시 start 후 이전 세대 스레드가 예외로 끝남 → 오탐 없음")
    h.reset_data_dir()
    seed_config(virtual_1_is_running=True)
    raw_before = raw_config()
    bot = VWAPBot("VIRTUAL_1")
    events = capture_emits(bot)
    entered, release, second = threading.Event(), threading.Event(), threading.Event()
    old = {}

    def step():
        if not entered.is_set():
            entered.set()
            release.wait(WAIT)          # 이전 세대가 주기 실행 중인 상태를 만든다
        else:
            second.set()

    def warn():
        if threading.current_thread() is old.get("t"):
            raise RuntimeError("이전 세대 스레드 예외(테스트)")

    bot._loop_step = step
    bot._log_trade_file_warnings = warn
    bot.start()
    old["t"] = bot.thread
    entered.wait(WAIT)
    bot.stop()
    bot.start()                          # 세대 2
    new_t = bot.thread
    release.set()                        # 세대 1 주기 종료 → finally 에서 예외 → 스레드 사망
    old["t"].join(WAIT)
    second.wait(WAIT)
    st = bot.get_status()
    check("이전 세대 스레드는 종료, 새 세대 스레드는 살아 있고 주기 실행",
          not old["t"].is_alive() and new_t.is_alive() and second.is_set())
    check("running=True 유지, get_status is_running=True", bot.running is True and st["is_running"] is True)
    check("설정 파일 변경 없음(새 세대 상태를 덮어쓰지 않음)", raw_config() == raw_before)
    check("THREAD_CRASH 이벤트 없음", not any(e[1] == "THREAD_CRASH" for e in events), f"{events}")
    bot.stop()
    new_t.join(WAIT)
    check("정리: 새 세대도 STOP 으로 정상 종료", not new_t.is_alive())


def test_crash_after_user_stop():
    print("\n4. 사용자 STOP 뒤 이전 세대 스레드가 예외로 끝남 → 자동정지 아님")
    h.reset_data_dir()
    seed_config(virtual_3_is_running=False)
    raw_before = raw_config()
    bot = VWAPBot("VIRTUAL_3")
    events = capture_emits(bot)
    entered, release = threading.Event(), threading.Event()

    def step():
        entered.set()
        release.wait(WAIT)

    def warn():
        raise RuntimeError("정지 후 예외(테스트)")

    bot._loop_step = step
    bot._log_trade_file_warnings = warn
    bot.start()
    t = bot.thread
    entered.wait(WAIT)
    bot.stop()
    release.set()
    t.join(WAIT)
    check("스레드 종료, running=False", not t.is_alive() and bot.running is False)
    check("정지 사유는 '사용자 요청' 그대로", bot._stop_note == "사용자 요청으로 정지되었습니다.", bot._stop_note)
    check("설정 파일 변경 없음 + THREAD_CRASH 이벤트 없음",
          raw_config() == raw_before and not any(e[1] == "THREAD_CRASH" for e in events), f"{events}")


def test_normal_stop():
    print("\n5. 정상 STOP → 자동정지 기록 없음")
    h.reset_data_dir()
    seed_config(virtual_1_is_running=True)
    raw_before = raw_config()
    bot = VWAPBot("VIRTUAL_1")
    events = capture_emits(bot)
    ran = threading.Event()
    bot._loop_step = ran.set
    bot.start()
    t = bot.thread
    ran.wait(WAIT)
    bot.stop()
    t.join(WAIT)
    check("스레드 정상 종료 + 설정 파일 변경 없음 + THREAD_CRASH 없음",
          not t.is_alive() and raw_config() == raw_before and not any(e[1] == "THREAD_CRASH" for e in events))


def test_status_safeguard():
    print("\n6. get_status 보조 안전장치")
    h.reset_data_dir()
    seed_config(virtual_3_is_running=True, real_is_running=True)
    before = read_file_config()
    bot = VWAPBot("VIRTUAL_3")
    events = capture_emits(bot)
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    # 스레드 안의 처리(_on_thread_crash)까지 실패해 running=True 로 남은 상황을 흉내
    bot.running, bot.thread, bot._generation = True, dead, 1
    st = bot.get_status()
    after = read_file_config()
    check("running=True + 죽은 스레드 → is_running=False, BOT_STOPPED, 사유 표시",
          st["is_running"] is False and st["reason_code"] == "BOT_STOPPED" and "비정상 종료" in st["reason_text"],
          st["reason_text"][:80])
    check("메모리 running=False + virtual_3 자동정지 영속화(THREAD_CRASH), 다른 키 그대로",
          bot.running is False and after.get("virtual_3_is_running") is False
          and (after.get("virtual_3_auto_stop") or {}).get("reason_code") == "THREAD_CRASH"
          and changed_keys(before, after) == ["virtual_3_auto_stop", "virtual_3_is_running"],
          f"{changed_keys(before, after)}")
    bot.get_status()
    check("BOT_STOP(THREAD_CRASH, by=status_check) 은 1회만(다시 조회해도 반복 안 함)",
          events.count(("BOT_STOP", "THREAD_CRASH", "status_check")) == 1 and len(events) == 1, f"{events}")

    bot2 = VWAPBot("VIRTUAL_1")
    bot2.running = True                   # thread=None (섀도우·테스트의 직접 _loop_step 호출 형태)
    st2 = bot2.get_status()
    check("thread=None 이면 대상 아님(running 유지)", bot2.running is True and st2["is_running"] is True)


# ---------------------------------------------------------------------------
STARTED = []
_orig_start = VWAPBot.start


def _fake_start(self):
    STARTED.append(self.mode)
    return True


def test_crash_then_restart():
    print("\n7. 스레드 사망 → 서버 재시작(restore_active_bots) 연계")
    h.reset_data_dir()  # 설정 파일 없음 → import 시 복구 대상 없음
    VWAPBot.start = _fake_start
    try:
        import api.vwap_api as vapi
    finally:
        VWAPBot.start = _orig_start

    h.reset_data_dir()
    seed_config(real_is_running=True, virtual_1_is_running=True)
    VwapConfigManager.save_tracked_orders({"orders": {}, "last_qty": {"TEST": "abc"}}, "REAL")
    bot = VWAPBot("REAL")
    bot._loop_step = lambda: None
    bot.start()
    bot.thread.join(WAIT)

    STARTED.clear()
    for b in list(vapi.virtual_bots.values()) + [vapi.real_bot]:
        b.running = False
        b._stop_note = ""
    VWAPBot.start = _fake_start
    try:
        vapi.restore_active_bots()
    finally:
        VWAPBot.start = _orig_start
    check("restore → REAL 은 다시 켜지지 않음, VIRTUAL_1 은 정상 복구", STARTED == ["VIRTUAL_1"], f"{STARTED}")
    note = vapi.real_bot._stop_note
    check("재시작 후 REAL 정지 사유 '자동 정지됨(...)'에 스레드 비정상 종료 표시",
          note.startswith("자동 정지됨(") and "루프 스레드 비정상 종료" in note and "START" in note, note[:80])


def test_start_api_overwrites_record():
    print("\n8. START 직후 스레드 사망 → 기록 유지 / 다른 저장이 덮어쓴 경우 → 상태 조회가 복원")
    import api.vwap_api as vapi              # 7번에서 이미 안전하게 import 됨
    from flask import Flask
    from core.vwap.crypto import VwapCrypto
    h.reset_data_dir()
    seed_config(real_is_running=False, virtual_1_is_running=True, real_ticker="KEEP")
    VwapConfigManager.save_tracked_orders({"orders": {}, "last_qty": {"TEST": "abc"}}, "REAL")
    bot = VWAPBot("REAL")
    events = capture_emits(bot)
    bot._loop_step = lambda: None
    real_start = bot.start

    def start_then_die():
        ok = real_start()
        bot.thread.join(WAIT)                # START 요청이 끝나기 전에 스레드 사망·영속화까지 끝나는 순서를 고정
        return ok

    bot.start = start_then_die
    app = Flask(__name__)
    app.register_blueprint(vapi.vwap_bp, url_prefix="/vwap")
    cli = app.test_client()
    cli.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    orig_bot = vapi.real_bot
    vapi.real_bot = bot
    try:
        r = cli.post("/vwap/api/control", json={"action": "start", "mode": "REAL"})
        kept = read_file_config()
        check("START 200 직후 스레드가 죽어도 자동정지 기록이 파일에 남음(API 저장이 덮지 않음)",
              r.status_code == 200 and kept.get("real_is_running") is False and bot.running is False
              and (kept.get("real_auto_stop") or {}).get("reason_code") == "THREAD_CRASH", f"{r.status_code}")

        # 다시 START: '가동 중' 저장과 start() 사이에 대시보드의 상태 조회가 끼어드는 순서를 고정
        bot._load_tracked = lambda: None

        def status_then_start():
            bot.get_status()
            return real_start()

        bot.start = status_then_start
        r = cli.post("/vwap/api/control", json={"action": "start", "mode": "REAL"})
        again = read_file_config()
        check("다시 START 도중 상태 조회가 끼어들어도 가동 중으로 저장됨(옛 기록이 되살아나지 않음)",
              r.status_code == 200 and bot.running is True and again.get("real_is_running") is True
              and again.get("real_auto_stop") is None, f"{again.get('real_auto_stop')}")
        t = bot.thread
        bot.stop()
        t.join(WAIT)
        del bot._load_tracked                # 다시 원래의 손상된 파일 읽기로
        bot.start = start_then_die
        events.clear()
        cli.post("/vwap/api/control", json={"action": "start", "mode": "REAL"})
    finally:
        vapi.real_bot = orig_bot
    VwapConfigManager.set_run_state("REAL", True, auto_stop=None)   # 다른 저장이 기록을 덮어쓴 상황
    clobbered = read_file_config()
    st = bot.get_status()
    after = read_file_config()
    check("상태 조회 후 real_is_running=False + 자동정지 기록 복원(원래 예외 이름 유지)",
          after.get("real_is_running") is False
          and (after.get("real_auto_stop") or {}).get("reason_code") == "THREAD_CRASH"
          and "ValueError" in str((after.get("real_auto_stop") or {}).get("text")), f"{after.get('real_auto_stop')}")
    check("바뀐 키는 real 두 개뿐, 화면은 정지 상태",
          changed_keys(clobbered, after) == ["real_auto_stop", "real_is_running"] and st["is_running"] is False,
          f"{changed_keys(clobbered, after)}")
    raw = raw_config()
    bot.get_status()
    check("다시 조회해도 파일을 또 쓰지 않고, BOT_STOP(THREAD_CRASH)도 1회뿐",
          raw_config() == raw and sum(1 for e in events if e[1] == "THREAD_CRASH") == 1, f"{events}")

    bot._load_tracked = lambda: None         # 원인 해소 후 사용자가 다시 START
    real_start()
    t = bot.thread
    VwapConfigManager.set_run_state("REAL", True, auto_stop=None)
    raw = raw_config()
    st = bot.get_status()
    check("정상 재가동 중에는 되살리지 않음", raw_config() == raw and st["is_running"] is True)
    bot.stop()
    t.join(WAIT)
    bot.get_status()
    check("재가동 후 사용자 STOP 에도 옛 자동정지 기록이 되살아나지 않음", raw_config() == raw)


def test_thread_start_failure():
    print("\n9. 스레드 생성 실패(can't start new thread) → 좀비로 남지 않음")
    h.reset_data_dir()
    seed_config(virtual_1_is_running=True)
    bot = VWAPBot("VIRTUAL_1")
    orig = threading.Thread.start

    def fail(self):
        raise RuntimeError("can't start new thread")

    threading.Thread.start = fail
    raised = False
    try:
        bot.start()
    except RuntimeError:
        raised = True
    finally:
        threading.Thread.start = orig
    st = bot.get_status()
    after = read_file_config()
    check("start 예외 → 상태 조회에서 정지로 처리 + 영속화",
          raised and st["is_running"] is False and bot.running is False
          and after.get("virtual_1_is_running") is False
          and (after.get("virtual_1_auto_stop") or {}).get("reason_code") == "THREAD_CRASH")


def main():
    print("=" * 70)
    print(" VWAP 루프 스레드 사망 = 자동정지(ADR-0017) 검증 (네트워크 차단, 임시 DATA_DIR: %s)" % h.TMP_DIR)
    print("=" * 70)
    tests = [test_real_load_tracked_crash, test_virtual_finally_crash, test_generation_swap_no_false_positive,
             test_crash_after_user_stop, test_normal_stop, test_status_safeguard, test_crash_then_restart,
             test_start_api_overwrites_record, test_thread_start_failure]
    for fn in tests:
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            print(f"  [FAIL] {fn.__name__} 실행 중 예외")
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
