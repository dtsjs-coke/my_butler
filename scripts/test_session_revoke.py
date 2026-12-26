"""
로그아웃·비밀번호 변경 시 로그인 무효화, 현재 비밀번호 확인(ADR-0018) 검증 스크립트 — Flask test_client 만 사용, 네트워크 없음.

  S1. 로그아웃: 그 쿠키(복사본 포함)만 무효, 다른 기기 유지, 서버 재시작 후에도 무효
  S2. 비밀번호 변경: 현재 비밀번호 필요, 10자 이상, 현재와 달라야 함. 다른 로그인 전부 무효, 바꾼 화면은 새 쿠키로 계속
  S3. 토스 키·계좌: 실제로 바꿀 때만 현재 비밀번호 필요(그대로 저장하거나 가린 값이면 요구하지 않음)
  S4. 비밀번호 시도 제한을 로그인과 공유(429)
  S5. 상태 파일: 요청마다 읽지 않음, 손상 시 모두 다시 로그인, 저장 실패, 만료 항목 정리, 비밀번호 저장 실패 시 원래대로
  S6. 변경 도중 옛 비밀번호로 통과한 로그인은 무효
  S7. 네트워크 0회, 운영 data/ 해시 전후 동일

실행: PYTHONUTF8=1 venv312\\Scripts\\python.exe scripts\\test_session_revoke.py
"""
import json
import logging
import os
import shutil
import sys
import time
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_vwap_config_guard as g  # noqa: E402  (로거 등록 + 임시 DATA_DIR + 네트워크 차단 + API import)

from api import login_throttle as lt  # noqa: E402
from core.vwap import login_sessions as ls  # noqa: E402

h, va, cm, check = g.h, g.va, g.cm, g.check
VwapConfigManager, VwapCrypto = g.VwapConfigManager, g.VwapCrypto
logging.getLogger("butler_auth").setLevel(logging.CRITICAL + 1)

PW, NEW_PW = "old-password-1", "new-password-22"


def reset(**over):
    h.reset_data_dir()
    ls._forget_memory()
    va.login_throttle = lt.LoginThrottle()
    g.seed(admin_password_hash=VwapCrypto.hash_password(PW), toss_client_id="cid", toss_client_secret="secret-abcdef",
           toss_account_seq="12345", **over)


def raw_client():
    c = g.client()
    c.delete_cookie("vwap_session")
    return c


def login(pw=PW):
    c = raw_client()
    return c, c.post("/vwap/login", json={"password": pw}).status_code


def cookie(c):
    return c.get_cookie("vwap_session").value


def alive(c):
    return c.get("/vwap/api/config").status_code == 200


def with_cookie(token):
    c = raw_client()
    c.set_cookie("vwap_session", token)
    return c


def save(c, **body):
    return c.post("/vwap/api/config", json=body)


def state_path():
    return os.path.join(cm.DATA_DIR, ls.FILE_NAME)


# ---------------------------------------------------------------------------
def test_logout():
    print("\nS1. 로그아웃")
    reset()
    a, b = login()[0], login()[0]
    copied = with_cookie(cookie(a))
    check("전제: 두 기기와 복사한 쿠키 모두 사용 가능, 상태 파일 없음", alive(a) and alive(b) and alive(copied)
          and not os.path.exists(state_path()))
    r = a.post("/vwap/logout")
    check("로그아웃하면 복사한 쿠키도 무효(401)", r.status_code == 200 and not alive(copied))
    check("로그인 화면도 복사한 쿠키를 받지 않음", "vwap_dashboard" not in copied.get("/vwap/").get_data(as_text=True)
          and copied.get("/vwap/").get_data(as_text=True) == raw_client().get("/vwap/").get_data(as_text=True))
    check("다른 기기는 유지", alive(b))
    ls._forget_memory()
    check("서버를 재시작해도 로그아웃한 쿠키는 무효, 다른 기기는 유지", not alive(copied) and alive(b))
    before = open(state_path(), "rb").read()
    raw_client().post("/vwap/logout")
    with_cookie("garbage").post("/vwap/logout")
    check("쿠키가 없거나 엉터리인 로그아웃은 파일을 쓰지 않음", open(state_path(), "rb").read() == before)
    token = VwapCrypto.generate_session_token("admin")
    hdr = {"Authorization": "Bearer " + token}
    raw_client().post("/vwap/logout", headers=hdr)
    check("Bearer 로 보낸 토큰도 무효", raw_client().get("/vwap/api/config", headers=hdr).status_code == 401)
    old = VwapCrypto.encrypt(json.dumps({"username": "admin", "created_at": time.time()}))
    check("번호(sid)·세대가 없는 예전 형식 토큰은 무효(배포 때 한 번 다시 로그인)", not VwapCrypto.verify_session_token(old))


def test_password_change():
    print("\nS2. 비밀번호 변경")
    reset()
    a, b = login()[0], login()[0]
    old_a = cookie(a)
    before = g.raw()
    cases = {"현재 비밀번호 없음": (dict(new_admin_password=NEW_PW), 403, "current_password_required"),
             "현재 비밀번호 틀림": (dict(new_admin_password=NEW_PW, current_password="nope"), 403, "invalid_password"),
             "10자 미만": (dict(new_admin_password="short-pw1", current_password=PW), 400, "invalid_value"),
             "현재와 같음": (dict(new_admin_password=PW, current_password=PW), 400, "invalid_value"),
             "공백만": (dict(new_admin_password=" " * 12, current_password=PW), 400, "invalid_value"),
             "현재 비밀번호가 글자가 아님": (dict(new_admin_password=NEW_PW, current_password=[1]), 403, "current_password_required")}
    for name, (body, status, reason) in cases.items():
        r = save(a, toss_client_id="cid2", **body)
        j = r.get_json()
        check(f"{name} → {status} {reason}, 아무것도 저장 안 함", r.status_code == status and j["reason"] == reason and j["message"]
              and g.raw() == before, (r.status_code, j))
    check("실패한 뒤에도 로그인은 그대로", alive(a) and alive(b))
    r = save(a, new_admin_password=NEW_PW, current_password=PW)
    check("변경 성공, 바꾼 화면은 새 쿠키로 계속", r.status_code == 200 and cookie(a) != old_a and alive(a), r.get_json())
    check("다른 기기와 예전 쿠키는 즉시 무효", not alive(b) and not alive(with_cookie(old_a)))
    ls._forget_memory()
    check("재시작 후에도 예전 쿠키 무효·새 쿠키 유효", not alive(b) and not alive(with_cookie(old_a)) and alive(a))
    check("새 비밀번호로만 로그인", login(NEW_PW)[1] == 200 and login(PW)[1] == 401)
    check("상태 파일에 비밀번호·쿠키가 없음", all(s not in open(state_path(), encoding="utf-8").read() for s in (PW, NEW_PW, old_a)))


def test_toss_keys():
    print("\nS3. 토스 키·계좌")
    reset()
    a = login()[0]
    masked = a.get("/vwap/api/config").get_json()["config"]
    r = save(a, toss_client_id=masked["toss_client_id"], toss_client_secret=masked["toss_client_secret"],
             toss_account_seq=masked["toss_account_seq"])
    cfg = VwapConfigManager.load_config()
    check("화면에 보이던 값 그대로 저장 → 비밀번호 요구 없음, 키 보존", r.status_code == 200 and cfg["toss_client_secret"] == "secret-abcdef"
          and cfg["toss_account_seq"] == "12345", r.get_json())
    r = save(a, toss_client_secret="", toss_account_seq=None, toss_client_id="cid")
    check("비워 두면 바꾸지 않음", r.status_code == 200 and VwapConfigManager.load_config()["toss_client_secret"] == "secret-abcdef")
    before = g.raw()
    bodies = [{"toss_client_id": "cid2"}, {"toss_client_secret": "another-secret"}, {"toss_account_seq": "99999"}, {"toss_client_id": ""}]
    codes = [save(a, **b).status_code for b in bodies]
    check("하나라도 실제로 바꾸면 현재 비밀번호 필요(403), 저장 안 함", codes == [403] * 4 and g.raw() == before, codes)
    r = save(a, toss_client_secret="another-secret", toss_account_seq="99999", current_password=PW)
    cfg = VwapConfigManager.load_config()
    check("현재 비밀번호가 맞으면 저장", r.status_code == 200 and cfg["toss_client_secret"] == "another-secret" and cfg["toss_account_seq"] == "99999")
    check("토스 키만 바꾸면 로그인은 풀리지 않음", alive(a))
    before = g.raw()
    r = save(a, toss_client_secret="third-secret", real_n_percent=1.0, current_password=PW)
    check("받지 않는 칸이 섞이면 400, 아무것도 저장하지 않음", r.status_code == 400 and g.raw() == before, r.get_json())


def test_throttle_shared():
    print("\nS4. 시도 제한 공유")
    reset()
    a = login()[0]
    codes = [save(a, new_admin_password=NEW_PW, current_password="wrong").status_code for _ in range(5)]
    r = save(a, new_admin_password=NEW_PW, current_password=PW)
    check("5번 틀리면 맞는 비밀번호도 429 + 남은 시간 안내", codes == [403] * 5 and r.status_code == 429
          and r.headers.get("Retry-After") == str(r.get_json()["retry_after"]) and "초 뒤" in r.get_json()["message"], (codes, r.status_code))
    check("로그인 시도도 함께 잠김", login()[1] == 429)
    check("이미 로그인한 화면은 계속 사용", alive(a))


def test_state_file():
    print("\nS5. 상태 파일")
    reset()
    a, b = login()[0], login()[0]
    b.post("/vwap/logout")
    alive(a)
    with mock.patch.object(ls, "_load", side_effect=AssertionError("파일을 다시 읽음")):
        check("요청마다 파일을 다시 읽지 않음", all(alive(a) for _ in range(5)))

    ls.revoke("expired", time.time() - 1)
    ls.revoke("live", time.time() + 100)
    saved = json.load(open(state_path(), encoding="utf-8"))["revoked"]
    check("만료된 항목은 정리", "expired" not in saved and "live" in saved, list(saved))

    token = cookie(a)
    with mock.patch.object(cm, "_write_json_atomic", side_effect=OSError("disk full")):
        a.post("/vwap/logout")
        check("저장에 실패해도 로그아웃한 쿠키는 즉시 무효", not alive(with_cookie(token)))
        c = login()[0]
        r = save(c, new_admin_password=NEW_PW, current_password=PW)
    check("비밀번호 변경 저장 실패 → 500, 옛 비밀번호·로그인 유지", r.status_code == 500 and alive(c) and login()[1] == 200, r.status_code)

    real_write = cm._write_json_atomic

    def fail_config_only(path, data):
        if path == cm.CONFIG_PATH:
            raise OSError("disk full")
        return real_write(path, data)
    with mock.patch.object(cm, "_write_json_atomic", side_effect=fail_config_only):
        r = save(c, new_admin_password=NEW_PW, current_password=PW)
    ls._forget_memory()
    check("설정 파일만 저장 실패 → 세대도 원래대로(재시작 후 로그인 유지)", r.status_code == 500 and alive(c), r.status_code)

    with open(state_path(), "w", encoding="utf-8") as f:
        f.write("{broken")
    ls._forget_memory()
    check("상태 파일이 손상되면 모두 다시 로그인", not alive(c))
    d, code = login()
    ls._forget_memory()
    check("다시 로그인하면 정상(재시작 후에도 유지)", code == 200 and alive(d))


def test_login_race():
    print("\nS6. 비밀번호 변경과 동시에 들어온 로그인")
    reset()
    a = login()[0]
    real_verify = VwapCrypto.verify_password
    fired = []

    def verify_then_change(pw, stored):
        ok = real_verify(pw, stored)
        if not fired:                 # 로그인 요청이 옛 비밀번호 확인을 통과한 직후, 다른 화면에서 비밀번호를 바꿈
            fired.append(1)
            fired.append(save(a, new_admin_password=NEW_PW, current_password=PW).status_code)
        return ok
    with mock.patch.object(VwapCrypto, "verify_password", staticmethod(verify_then_change)):
        late, code = login()
    check("옛 비밀번호로 늦게 발급된 쿠키는 쓸 수 없음", fired[1:] == [200] and not alive(late), (fired, code))
    check("비밀번호를 바꾼 화면은 유지", alive(a))


def main():
    print("=" * 70)
    print(" 로그인 무효화·현재 비밀번호 확인(ADR-0018) 검증 — 네트워크 없음")
    print("=" * 70)
    for fn in (test_logout, test_password_change, test_toss_keys, test_throttle_shared, test_state_file, test_login_race):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            print(f"  [FAIL] {fn.__name__} 실행 중 예외")
            traceback.print_exc()
    print("\nS7. 안전")
    check("네트워크 연결 시도 0회", not g.NET_ATTEMPTS, g.NET_ATTEMPTS[:3])
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음(해시 동일)", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print("\n" + "=" * 70)
    print(f" 결과: {passed}/{len(h.RESULTS)} 통과")
    print("=" * 70)
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
