"""
옛 봇 떼어 내기(설계 9.4장)와 줄어든 설정 API 검증 — 네트워크/실제 Discord 전송/실주문 없이 실행됩니다.

검증 항목
  1. api.vwap_api 를 불러오기만 하면 설정 파일이 바뀌지 않고, 옛 봇 모듈을 불러오지 않음
  2. retire_old_bots — 실거래 켜짐, 가상 켜짐, 옛·새 둘 다 켜짐, 다른 프로세스, 아무것도 없음
  3. start_accounts 는 옛 봇을 정리한 뒤에 새 계좌를 켬
  4. /vwap/api/config 의 조회 칸과 저장 규칙
  5. 없앤 API 는 404, /vwap/legacy 는 로그인 전에는 로그인으로, 로그인 뒤에는 새 실거래 화면으로
  6. 네트워크 연결 시도 0회, 운영 data/ 해시 전후 동일

실행:  python scripts/test_vwap_retire.py
"""
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

logging.getLogger("vwap_bot").setLevel(logging.CRITICAL + 1)
logging.getLogger("butler_auth").setLevel(logging.CRITICAL + 1)

import test_vwap_reliability as h  # noqa: E402  (임시 DATA_DIR, Discord 전송 끄기)

NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import core.vwap.config_manager as cm  # noqa: E402

cm.load_dotenv = lambda *a, **k: False      # 로컬 .env 의 실제 값이 섞이지 않게
for _k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_ACCOUNT_SEQ", "VWAP_ADMIN_PASSWORD"):
    os.environ.pop(_k, None)

from flask import Flask  # noqa: E402
from core.trading import live_lease, status  # noqa: E402
from core.trading.accounts import AccountStore  # noqa: E402
from core.trading.lab import job as trading_job  # noqa: E402
from core.trading.live_orders import AID  # noqa: E402
from core.trading.paper_runner import PaperHub  # noqa: E402
from core.vwap.config_manager import VwapConfigManager  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

check = h.check
PW = "old-password-1"
OLD_MODULES = ("core.vwap.bot", "core.vwap.broker", "core.vwap.strategy", "core.vwap.shadow", "core.vwap.replay",
               "core.vwap.bars_store", "core.vwap.bar_source", "core.vwap.backtester", "core.vwap.strategies",
               "core.vwap.trade_metrics", "backtest")


class Notes:
    def __init__(self):
        self.sent = []

    def notify(self, key, message):
        self.sent.append(message)


def seed(**over):
    cfg = VwapConfigManager.get_default_config()
    cfg.update(over)
    VwapConfigManager.save_config(cfg)


def raw():
    with open(cm.CONFIG_PATH, "rb") as f:
        return f.read()


def saved():
    return json.loads(raw())


def world():
    """빈 임시 설정·자리표·사건 저장소. 알림은 Notes 에 모읍니다."""
    h.reset_data_dir()
    root = os.path.join(cm.DATA_DIR, "trade_accounts")
    live_lease.FOLDER = os.path.join(root, AID)
    live_lease._conflict = False
    live_lease._starting.clear()
    notes = Notes()
    status._hub = PaperHub(AccountStore(root), None, notes)
    return notes


def new_side_running():
    os.makedirs(live_lease.FOLDER, exist_ok=True)
    path = os.path.join(live_lease.FOLDER, "run.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"running": True}, f)
    return path


# ---------------------------------------------------------------------------
def test_import():
    print("\n1. 불러오기만 했을 때")
    world()
    trading_job._manager = trading_job.JobManager(folder=os.path.join(h.TMP_DIR, "jobs"))
    seed(real_is_running=True, virtual_1_is_running=True)
    before = raw()
    import api.vwap_api as va
    check("설정 파일이 바뀌지 않음", raw() == before)

    # 이 시험 도구가 옛 모듈을 이미 불러왔으므로, 서버가 무엇을 불러오는지는 새 프로세스에서 봅니다
    boot = ("import sys, socket\n"
            "def no_net(*a, **k): raise OSError('network blocked')\n"
            "socket.socket.connect = socket.socket.connect_ex = no_net\n"
            f"sys.path.insert(0, {PROJECT_ROOT!r})\n"
            "import dotenv; dotenv.load_dotenv = lambda *a, **k: False\n"
            "import core.vwap.config_manager as cm\n"
            f"cm.DATA_DIR, cm.CONFIG_PATH = {cm.DATA_DIR!r}, {cm.CONFIG_PATH!r}\n"
            "from core.trading.lab import job\n"
            f"job._manager = job.JobManager(folder={os.path.join(h.TMP_DIR, 'boot_jobs')!r})\n"
            "import api.flask_app\n"
            f"print('OLD', [m for m in sys.modules if m.startswith({OLD_MODULES!r})])\n")
    done = subprocess.run([sys.executable, "-X", "utf8", "-c", boot], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120)
    check("서버를 불러와도 옛 봇 모듈을 불러오지 않음", "OLD []" in done.stdout, (done.stdout[-500:], done.stderr[-1500:]))
    check("새 프로세스로 불러와도 설정 파일 그대로", raw() == before)
    return va


def test_retire(va):
    print("\n2. retire_old_bots")
    notes = world()
    seed(real_is_running=True, real_ticker="KEEP")
    va.retire_old_bots()
    cfg, events = saved(), status._hub.events.read()
    record = cfg.get("real_auto_stop") or {}
    check("실거래 켜짐 → 꺼짐 + MOVED 와 까닭", cfg["real_is_running"] is False and record.get("reason_code") == "MOVED"
          and record.get("text") == va.MOVED_STOP_TEXT and cfg["real_ticker"] == "KEEP", record)
    check("Discord 로 한 번 알림", len(notes.sent) == 1 and va.MOVED_STOP_TEXT in notes.sent[0], notes.sent)
    check("사건 기록에 남음", [(e["type"], e["level"], e["account_id"]) for e in events] == [("MOVED", "critical", AID)], events)
    before = raw()
    va.retire_old_bots()
    check("다시 불러도 파일 그대로, 알림 추가 없음", raw() == before and len(notes.sent) == 1)

    notes = world()
    seed(virtual_1_is_running=True, virtual_3_is_running=True)
    va.retire_old_bots()
    cfg = saved()
    check("가상 켜짐 → 꺼짐 + MOVED, 실거래 기록은 건드리지 않음",
          all(cfg[f"virtual_{n}_is_running"] is False and cfg[f"virtual_{n}_auto_stop"]["reason_code"] == "MOVED" for n in (1, 3))
          and cfg.get("virtual_2_auto_stop") is None and cfg.get("real_auto_stop") is None)
    check("가상은 알림·사건 없음", not notes.sent and not status._hub.events.read())

    notes = world()
    seed(real_is_running=True)
    run_path = new_side_running()
    run_before = open(run_path, "rb").read()
    va.retire_old_bots()
    ok, why = live_lease.acquire("new", restoring=True)
    check("옛·새 둘 다 켜짐 → 옛 쪽은 끄고 알림", saved()["real_is_running"] is False and len(notes.sent) == 1, notes.sent)
    check("새 쪽도 이어서 켜지 않음(저장 파일은 그대로)", not ok and why == live_lease.BOTH
          and open(run_path, "rb").read() == run_before, why)
    live_lease._conflict = False

    notes = world()
    seed(real_is_running=True)
    before = raw()
    with mock.patch.object(live_lease, "_take_file", return_value=False):
        va.retire_old_bots()
    check("다른 프로세스가 돌리는 중 → 파일 그대로, 알림 없음", raw() == before and not notes.sent)

    notes = world()
    seed()
    before = raw()
    va.retire_old_bots()
    check("켜진 봇이 없으면 아무것도 하지 않음", raw() == before and not notes.sent)

    world()
    va.retire_old_bots()
    check("설정 파일이 없으면 만들지 않음", not os.path.exists(cm.CONFIG_PATH))

    world()
    with open(cm.CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write("{broken")
    va.retire_old_bots()
    check("깨진 설정 파일은 덮어쓰지 않음", raw() == b"{broken")


def test_start_accounts(va):
    print("\n3. start_accounts 순서")
    world()
    seed(real_is_running=True)
    seen = []
    with mock.patch.object(status, "start_all", lambda: seen.append(saved()["real_is_running"])):
        va.start_accounts()
    check("옛 봇을 끈 뒤에 새 계좌를 켬", seen == [False], seen)
    with mock.patch.object(va, "retire_old_bots", side_effect=OSError("x")), \
            mock.patch.object(status, "start_all", lambda: seen.append("started")):
        va.start_accounts()
    check("정리에 실패해도 새 계좌는 켬", seen[-1] == "started", seen)


def make_client(va, login=True):
    app = Flask(__name__, template_folder=os.path.join(PROJECT_ROOT, "api", "templates"))
    app.register_blueprint(va.vwap_bp, url_prefix="/vwap")
    c = app.test_client()
    if login:
        c.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return c


def test_config_api(va):
    print("\n4. 설정 API")
    world()
    seed(admin_password_hash=VwapCrypto.hash_password(PW), toss_client_id="cid", toss_client_secret="secret-abcdef",
         toss_account_seq="12345678", real_auto_stop={"reason_code": "MOVED", "text": "옮김", "at": ""})
    c = make_client(va)
    shown = c.get("/vwap/api/config").get_json()["config"]
    check("조회는 키 세 개와 real_auto_stop 만", set(shown) == {"toss_client_id", "toss_client_secret", "toss_account_seq", "real_auto_stop"}
          and shown["toss_client_id"] == "cid" and shown["real_auto_stop"]["text"] == "옮김", sorted(shown))
    check("비밀값은 가려서 보냄", shown["toss_client_secret"] == "secr" + "*" * 9 and shown["toss_account_seq"] == "1234****", shown)

    before = raw()
    for name, body in (("매매 설정", {"real_ticker": "TSLA"}), ("실행 상태", {"real_is_running": True}),
                       ("비밀번호 해시", {"admin_password_hash": "x"}),
                       ("받는 칸과 섞임", {"toss_client_id": "cid2", "real_n_percent": 1, "current_password": PW})):
        r = c.post("/vwap/api/config", json=body)
        check(f"{name} → 400, 아무것도 저장하지 않음", r.status_code == 400 and r.get_json()["reason"] == "invalid_value"
              and raw() == before, (r.status_code, r.get_json()))
    r = c.post("/vwap/api/config", json={"toss_client_id": "cid2"})
    check("키를 바꾸려면 현재 비밀번호", r.status_code == 403 and raw() == before, r.status_code)
    r = c.post("/vwap/api/config", json={"toss_client_id": "cid2", "current_password": PW})
    check("비밀번호가 맞으면 저장", r.status_code == 200 and saved()["toss_client_id"] == "cid2", r.get_json())


def test_addresses(va):
    print("\n5. 없앤 API 와 옛 화면 주소")
    world()
    seed()
    c = make_client(va)
    gone = ["status", "control", "logs", "events", "backtest", "replay", "replay/latest", "replay/x", "shadow/status",
            "shadow/compare", "reset-trades"]
    codes = {p: (c.get("/vwap/api/" + p).status_code, c.post("/vwap/api/" + p, json={}).status_code) for p in gone}
    check("GET·POST 모두 404", all(v == (404, 404) for v in codes.values()), codes)
    r = make_client(va, login=False).get("/vwap/legacy")
    check("로그인 전 /vwap/legacy → 로그인", r.status_code == 302 and r.headers["Location"].endswith("/vwap/?next=/vwap/legacy"),
          (r.status_code, r.headers.get("Location")))
    r = c.get("/vwap/legacy")
    check("로그인 뒤 /vwap/legacy → 새 실거래 화면", r.status_code == 302 and r.headers["Location"].endswith("/vwap/real"),
          (r.status_code, r.headers.get("Location")))


def main():
    print("=" * 70)
    print(" 옛 봇 떼어 내기 검증 (네트워크 차단, 임시 DATA_DIR: %s)" % h.TMP_DIR)
    print("=" * 70)
    try:
        va = test_import()
        for fn in (test_retire, test_start_accounts, test_config_api, test_addresses):
            try:
                fn(va)
            except Exception:
                h.RESULTS.append((fn.__name__ + " (예외)", False))
                print(f"  [FAIL] {fn.__name__} 실행 중 예외")
                traceback.print_exc()
    except Exception:
        h.RESULTS.append(("api.vwap_api import (예외)", False))
        traceback.print_exc()
    print("\n6. 안전")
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
