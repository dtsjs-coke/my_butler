import os
import logging
from datetime import datetime
from flask import Blueprint, request, jsonify, render_template, make_response, redirect
from functools import wraps
from core.vwap.config_manager import VwapConfigManager, PROJECT_ROOT, RUN_STATE_MODES, run_state_keys
from core.vwap.crypto import VwapCrypto
from core.vwap import config_guard
from core.vwap import login_sessions
from core.trading import live_lease
from api import auth as butler_auth
from api import login_throttle as login_throttle_mod
from api import reauth as butler_reauth

logger = logging.getLogger("vwap_bot")

vwap_bp = Blueprint('vwap', __name__, template_folder='templates')

MOVED_STOP_TEXT = ("예전 실거래 봇은 이제 켤 수 없어 껐습니다. 가진 주식의 손절이 멈춰 있으니 토스 앱에서 확인하고, "
                   "새 실거래 화면을 써 주세요.")
MOVED_VIRTUAL_TEXT = "예전 가상 봇은 이제 돌지 않아 껐습니다. 새 가상매매 화면을 써 주세요."


def retire_old_bots():
    """(설계 9.4장) 옛 봇은 더 만들지 않습니다. 저장된 설정에 켜짐으로 남은 봇은 끄고 까닭을 남깁니다.
    start_accounts 가 새 계좌를 켜기 전에 부릅니다. 옛·새 실거래가 둘 다 켜짐이면 새 쪽도 켜지 않아야 하기 때문입니다.
    이미 자동으로 멈춘 기록이 있으면 그 까닭을 그대로 두고 켜짐 표시만 끕니다."""
    config = VwapConfigManager.load_config()
    for mode in RUN_STATE_MODES:
        run_key, stop_key = run_state_keys(mode)
        if not config.get(run_key):
            continue
        if mode == "REAL":
            ok, why = live_lease.acquire("legacy", restoring=True)
            if ok:
                live_lease.finish("legacy", False)
            elif why == live_lease.OTHER_PROCESS:   # 저장 파일은 돌고 있는 쪽의 것이라 고치지 않습니다
                logger.critical(f"⛔ [서버 초기화] 예전 실거래 기록을 고치지 않았습니다: {why}")
                continue
        previous = config.get(stop_key) if isinstance(config.get(stop_key), dict) else None
        text = MOVED_STOP_TEXT if mode == "REAL" else MOVED_VIRTUAL_TEXT
        record = previous or {"reason_code": "MOVED", "text": text, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        if not VwapConfigManager.set_run_state(mode, False, auto_stop=record):
            logger.critical(f"[서버 초기화] {mode} 봇이 멈춘 것을 저장하지 못했습니다")
        if previous:
            continue
        if mode != "REAL":
            logger.warning(f"[서버 초기화] {mode}: {text}")
            continue
        logger.critical(f"⛔ [서버 초기화] {text}")
        try:
            from core.trading import status as trading_status
            from core.trading.live_orders import AID
            trading_status.get_hub().events.live(AID, "예전 봇", "MOVED", text)
        except Exception as e:
            logger.error(f"[서버 초기화] 예전 실거래를 껐다는 알림을 남기지 못했습니다({type(e).__name__})")


def prepare_trading():
    """(설계 8.1장) 토스 키를 공유 연결에 넣고, 서버가 꺼지며 남은 기법 시험 작업을 정리합니다.
    서버가 뜰 때와 토스 키를 저장한 직후에 부릅니다. 하나가 실패해도 다른 하나와 서버는 그대로입니다."""
    try:
        from core.trading.toss_client import get_toss_client
        config = VwapConfigManager.load_config()
        get_toss_client().configure(config.get("toss_client_id"), config.get("toss_client_secret"),
                                    config.get("toss_account_seq"))
    except Exception as e:
        logger.error(f"[토스] 키를 넣지 못했습니다({type(e).__name__})")
    try:
        from core.trading.lab import job as trading_job
        trading_job.get_job_manager().recover()
    except Exception as e:
        logger.error(f"[기법 시험] 남은 작업 정리 실패({type(e).__name__})")


def start_accounts():
    """(설계 12.4장) 옛 봇의 켜짐 표시를 끄고, 켜져 있던 새 계좌를 이어서 돌립니다. butler_pro.py 가 서버로 뜰 때 한 번만 부릅니다.
    이 파일을 불러오는 것만으로는 켜지지 않습니다(시험이나 도구가 진짜 계좌를 움직이지 않게). 실패해도 서버는 그대로 뜹니다."""
    try:
        retire_old_bots()
    except Exception as e:
        logger.error(f"[서버 초기화] 예전 봇 정리 실패({type(e).__name__})")
    try:
        from core.trading import status as trading_status
        trading_status.start_all()
    except Exception as e:
        logger.error(f"[가상 계좌] 시작 실패({type(e).__name__})")


# 블루프린트 로드 시 1회 자동 실행
prepare_trading()

# (ADR-0011 D9) 로그인 시도 제한 상태(프로세스 메모리, 재시작 시 초기화). 테스트는 이 객체를 고정 시계 인스턴스로 바꿔 끼운다.
login_throttle = login_throttle_mod.LoginThrottle()


def admin_required(f):
    """Admin 세션 토큰을 검증하는 API 데코레이터입니다."""
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        token = ""
        if auth_header.startswith('Bearer '):
            token = auth_header.split(' ')[1]
        
        if not token:
            token = request.cookies.get('vwap_session', '')
            
        if not VwapCrypto.verify_session_token(token, max_age_seconds=86400):
            return jsonify({"status": "failed", "reason": "unauthorized"}), 401
            
        return f(*args, **kwargs)
    return decorated


@vwap_bp.route('/legacy')
@butler_auth.page_login_required
def vwap_legacy():
    """옛 대시보드 주소. 즐겨찾기가 남아 있을 수 있어 새 실거래 화면으로 보냅니다."""
    return redirect('/vwap/real')


@vwap_bp.route('/')
def vwap_home():
    """로그인 상태면 현황 화면을, 아니면 로그인 게이트웨이 화면을 서빙합니다."""
    token = request.cookies.get('vwap_session', '')
    if VwapCrypto.verify_session_token(token):
        # (ADR-0011) 비공개 페이지에서 로그인하러 왔으면 원래 페이지로 돌려보낸다. 로그인 화면은 성공 시 reload 하므로
        # 같은 URL(/vwap/?next=...)이 세션과 함께 다시 들어와 여기서 리다이렉트된다.
        nxt = butler_auth.safe_next(request.args.get('next'))
        if nxt:
            return redirect(nxt)
        return render_template('trading_home.html')
    return render_template('vwap_login.html')


@vwap_bp.before_request
def refuse_other_sites():
    """다른 사이트의 화면이 보낸 로그인·로그아웃·설정 저장은 받지 않습니다. 시도 횟수를 대신 채워 잠그거나 로그아웃시키지 못하게 합니다.
    브라우저가 알려 줄 때만 압니다. 알리지 않는 옛 브라우저까지 막지는 않습니다."""
    if request.method == "POST" and request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        return jsonify({"status": "failed", "reason": "bad_origin",
                        "message": "이 화면에서 보낸 요청이 아니어서 거절했습니다. 새로고침 뒤 다시 해 주세요."}), 403


LOGIN_MAX_BODY = 16 * 1024      # 로그인 전에 받는 요청이라 앱 전체의 상한보다 작게 둡니다


@vwap_bp.route('/login', methods=['POST'])
def vwap_login():
    """Admin 비밀번호를 검증하여 암호화된 세션 토큰 쿠키를 발급합니다."""
    request.max_content_length = LOGIN_MAX_BODY
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        data = None
    password = data.get('password') if isinstance(data, dict) else None
    if not password or not isinstance(password, str):       # 비밀번호가 없는 요청은 시도로 세지 않는다
        return jsonify({"status": "failed", "reason": "invalid_password"}), 401

    # (ADR-0011 D9) 시도 제한: 잠겨 있으면 비밀번호를 검사하지 않고 429 (올바른 비밀번호여도 마찬가지)
    key = login_throttle_mod.client_key(request.headers, request.remote_addr)
    allowed, retry_after, ticket = login_throttle.acquire(key, exempt_global=butler_auth.is_direct_local_request())
    if not allowed:
        resp = jsonify({"status": "failed", "reason": "too_many_attempts", "retry_after": retry_after})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    # (ADR-0018) 비밀번호를 검사하기 전에 읽는다: 검사하는 사이 비밀번호가 바뀌면 이 로그인은 무효가 된다
    epoch = login_sessions.current_epoch()
    ok = False
    try:
        config = VwapConfigManager.load_config()
        stored = config.get("admin_password_hash") or ""
        # (ADR-0011 D10) salt 포함 KDF 해시와 상수 시간 비교. 옛 SHA-256 형식이면 needs_rehash=True
        ok, needs_rehash = VwapCrypto.verify_password(password, stored)
        if ok and needs_rehash:
            try:
                new_hash = VwapCrypto.hash_password(password)
                if VwapConfigManager.update_admin_password_hash(new_hash, expected_old=stored):
                    logger.info("[로그인] admin 비밀번호 해시를 새 형식으로 갱신했습니다.")
                else:
                    logger.warning("[로그인] admin 비밀번호 해시 갱신을 건너뛰었습니다(다음 로그인 때 재시도).")
            except Exception as e:  # 갱신 실패가 로그인을 막지 않게
                logger.error(f"[로그인] admin 비밀번호 해시 갱신 실패: {type(e).__name__}")
    finally:
        login_throttle.report(key, ticket, ok)

    if ok:
        token = VwapCrypto.generate_session_token("admin", epoch=epoch)
        
        # (ADR-0011) 토큰은 HttpOnly 쿠키로만 전달한다(본문에 싣지 않음 — 스크립트가 읽을 수 없게).
        response = make_response(jsonify({"status": "success"}))
        butler_auth.set_session_cookie(response, token)
        return response
    else:
        return jsonify({"status": "failed", "reason": "invalid_password"}), 401


@vwap_bp.route('/logout', methods=['POST'])
def vwap_logout():
    """로그아웃: 이 로그인을 서버에서 무효로 만들고(ADR-0018, 복사된 쿠키 포함) 세션 쿠키를 만료시킵니다."""
    tokens = [request.cookies.get('vwap_session', ''), request.headers.get('Authorization', '').removeprefix('Bearer ')]
    if not all([VwapCrypto.revoke_session_token(t) for t in tokens]):
        logger.error("[로그아웃] 무효 상태를 저장하지 못했습니다 — 서버를 재시작하면 이 로그인이 만료 전까지 다시 유효할 수 있습니다.")
    response = make_response(jsonify({"status": "success"}))
    butler_auth.clear_session_cookie(response)
    return response


def _mask_secret(value) -> str:
    return value[:4] + "*" * (len(value) - 4) if len(value) > 4 else "****"


def _is_new_secret(value, current) -> bool:
    """사용자가 새로 입력한 비밀값인지. 비어 있거나, 화면에 보여 준 가린 값 그대로거나, 지금 값과 같으면 False."""
    if not value or value == current:
        return False
    return not ("****" in value or value.count("*") >= 4 or (current and value == _mask_secret(current)))


def _invalid(message: str):
    return jsonify({"status": "failed", "reason": "invalid_value", "message": message}), 400


def _check_current_password(password):
    """(ADR-0018) 비밀번호·토스 키를 바꾸기 전의 본인 확인. 통과하면 None, 아니면 오류 응답.
    로그인과 시도 횟수를 함께 센다(api/reauth). 401 이 아니라 403: 로그인은 유효하므로 화면이 로그인으로 튕기면 안 된다."""
    if not isinstance(password, str) or not password:
        return jsonify({"status": "failed", "reason": "current_password_required",
                        "message": "비밀번호나 토스 키·계좌를 바꾸려면 현재 비밀번호를 입력해 주세요."}), 403
    outcome, retry_after = butler_reauth.verify_admin_password(password)
    if outcome == "throttled":
        resp = jsonify({"status": "failed", "reason": "too_many_attempts", "retry_after": retry_after,
                        "message": f"비밀번호를 여러 번 틀려 잠시 막혔습니다. {retry_after}초 뒤에 다시 시도해 주세요."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429
    if outcome != "ok":
        return jsonify({"status": "failed", "reason": "invalid_password",
                        "message": "현재 비밀번호가 맞지 않습니다. 아무것도 저장하지 않았습니다."}), 403
    return None


NEW_PASSWORD_MIN_LEN = 10


def _account_in_use(client_id: str, seq: str) -> str:
    """토스 계좌를 이 키와 순번으로 바꾸면 안 되는 까닭. 바꿔도 되면 빈 글자, 확인하지 못하면 안 되는 것으로 본다.
    봇의 기록은 지금 계좌의 것이다. 남은 채로 바꾸면 앞 계좌의 종목은 손절 없이 남고, 새 계좌에 직접 가진 같은 종목은 봇이 산 것으로 알고 팔 수 있다."""
    try:
        from core.trading.live_orders import AID
        from core.trading.status import get_live
        from core.trading.toss_client import TossCredentials
        live = get_live()
        if not live.store.exists() or not live.leaves_account(TossCredentials(client_id, "", seq).mark):
            return ""
        if live.alive():
            return ("실거래가 켜져 있거나 끝나지 않은 주문이 있어 토스 계좌를 바꾸지 않았습니다. "
                    "실거래를 끄고 주문이 모두 끝난 뒤 다시 저장해 주세요.")
        if live.store.book(AID).state.positions:
            return ("봇이 산 종목이 남아 있어 토스 계좌를 바꾸지 않았습니다. 실거래 화면에서 모두 팔고 끄거나, "
                    "종목마다 '더 보기'의 '봇에서 빼기'를 누른 뒤 다시 저장해 주세요.")
        return ""
    except Exception as e:
        logger.error(f"[실거래] 계좌를 바꿔도 되는지 확인하지 못했습니다({type(e).__name__})")
        return "실거래의 상태를 확인하지 못해 토스 계좌를 바꾸지 않았습니다. 실거래 화면을 확인해 주세요."


# 설정 저장에서 받는 칸. 그 밖의 칸이 하나라도 있으면 아무것도 저장하지 않습니다.
CONFIG_KEYS = ("toss_client_id", "toss_client_secret", "toss_account_seq", "new_admin_password", "current_password")


@vwap_bp.route('/api/config', methods=['GET', 'POST'])
@admin_required
def api_config():
    """토스 연결 키와 admin 비밀번호를 조회하거나 바꿉니다."""
    if request.method == 'GET':
        config = VwapConfigManager.load_config()
        shown = {"toss_client_id": config.get("toss_client_id", ""), "real_auto_stop": config.get("real_auto_stop")}
        for key in ("toss_client_secret", "toss_account_seq"):
            value = config.get(key)
            shown[key] = _mask_secret(value) if value else ""       # 민감 정보는 가려서 보냅니다
        return jsonify({"status": "success", "config": shown})

    # POST (설정 업데이트)
    new_data = request.get_json() or {}
    if not isinstance(new_data, dict):
        return _invalid("설정 저장 요청의 형식이 올바르지 않습니다.")
    if set(new_data) - set(CONFIG_KEYS):
        return _invalid("여기서는 토스 키와 비밀번호만 바꿀 수 있습니다. 아무것도 저장하지 않았습니다.")

    changes = {}
    if "toss_client_id" in new_data:
        val = new_data["toss_client_id"]
        changes["toss_client_id"] = "" if val is None else str(val)

    current_config = VwapConfigManager.load_config()
    if current_config.get(config_guard.LOAD_ERROR_KEY):
        # 읽지 못한 파일을 기본값으로 덮어쓰면 토스 키·비밀번호까지 사라진다
        return jsonify({"status": "failed", "reason": "config_unreadable",
                        "message": "설정 파일이 손상돼 읽을 수 없어 저장하지 않았습니다. 파일을 먼저 복구해 주세요."}), 500

    # 민감 정보 필드는 마스킹이 아닌 새로 입력된 평문인 경우에만 덮어씀
    for key in ["toss_client_secret", "toss_account_seq"]:
        val = new_data.get(key) or ""
        if not isinstance(val, str):
            return _invalid("토스 키·계좌 값은 글자로 입력해 주세요.")
        if _is_new_secret(val, current_config.get(key)):
            changes[key] = val

    # 2) (ADR-0018) 비밀번호·토스 키를 실제로 바꾸는 요청만 현재 비밀번호 확인
    new_pw = new_data.get("new_admin_password") or ""
    current_pw = new_data.get("current_password")
    if new_pw:
        if not isinstance(new_pw, str) or not new_pw.strip() or len(new_pw) > VwapCrypto.PW_MAX_LEN:
            return _invalid("새 비밀번호 형식이 올바르지 않습니다(문자열, 1024자 이하).")
        if len(new_pw) < NEW_PASSWORD_MIN_LEN:
            return _invalid(f"새 비밀번호는 {NEW_PASSWORD_MIN_LEN}자 이상이어야 합니다.")
        if new_pw == current_pw:
            return _invalid("새 비밀번호가 현재 비밀번호와 같습니다. 다른 비밀번호를 입력해 주세요.")
    toss_changed = any(key in changes and changes[key] != (current_config.get(key) or "")
                       for key in ("toss_client_id", "toss_client_secret", "toss_account_seq"))
    if "toss_account_seq" in changes and changes["toss_account_seq"] != (current_config.get("toss_account_seq") or ""):
        in_use = _account_in_use(changes.get("toss_client_id", current_config.get("toss_client_id")) or "", changes["toss_account_seq"])
        if in_use:
            return jsonify({"status": "failed", "reason": "live_running", "message": in_use}), 409
    if new_pw or toss_changed:
        denied = _check_current_password(current_pw)
        if denied:
            return denied

    # (ADR-0011 D10) 새 형식(scrypt/pbkdf2 + salt)으로 저장. 느리므로 저장 락 밖에서 계산한다
    if new_pw:
        changes["admin_password_hash"] = VwapCrypto.hash_password(new_pw)

    # 3) 영구 저장 — 최신 파일을 다시 읽어 '이번에 바꾼 항목만' 덮는다(동시에 들어온 다른 저장, 특히 비밀번호 변경을 되돌리지 않게).
    # (ADR-0016: 실행 상태 키는 파일의 최신 값을 유지 — 저장 도중 봇이 자동정지해도 덮어쓰지 않음)
    def commit():
        with VwapConfigManager.write_lock():
            latest = VwapConfigManager.load_config()
            if latest.get(config_guard.LOAD_ERROR_KEY):
                return False
            if (new_pw or toss_changed) and latest.get("admin_password_hash") != current_config.get("admin_password_hash"):
                return False  # 본인 확인을 하는 사이 비밀번호가 바뀌었다 -> 방금 한 확인은 더 이상 근거가 아니다
            latest.update(changes)
            try:
                VwapConfigManager.save_config(latest, preserve_run_state=True, raise_on_error=True)
                return True
            except Exception:
                return False

    # 비밀번호가 바뀌면 다른 모든 로그인을 무효로 한다(ADR-0018)
    if not (login_sessions.revoke_all(commit) if new_pw else commit()):
        return jsonify({"status": "failed", "reason": "save_failed",
                        "message": "설정을 저장하지 못했습니다. 다시 시도하고, 계속되면 저장 공간과 로그를 확인해 주세요."}), 500
    prepare_trading()
    response = jsonify({"status": "success", "message": "설정이 성공적으로 저장되었습니다."})
    if new_pw:
        logger.warning("[로그인] admin 비밀번호가 변경되어 다른 모든 로그인을 해제했습니다.")
        butler_auth.set_session_cookie(response, VwapCrypto.generate_session_token("admin"))
    return response


# 유저 매뉴얼(마크다운 원본). 경로는 고정이며 사용자 입력으로 만들지 않습니다.
USER_GUIDE_PATH = os.path.join(PROJECT_ROOT, "docs", "vwap_user_guide.md")


@vwap_bp.route('/api/user-guide', methods=['GET'])
@admin_required
def api_user_guide():
    """대시보드 '유저 매뉴얼' 탭용: docs/vwap_user_guide.md 원문을 그대로 돌려줍니다(렌더링은 화면에서)."""
    if not os.path.isfile(USER_GUIDE_PATH):
        return jsonify({"status": "failed", "reason": "not_found",
                        "message": "유저 매뉴얼 파일(docs/vwap_user_guide.md)을 찾을 수 없습니다."}), 404
    try:
        with open(USER_GUIDE_PATH, "r", encoding="utf-8") as f:
            text = f.read()
        mtime = os.path.getmtime(USER_GUIDE_PATH)
    except Exception as e:
        logger.error(f"[유저 매뉴얼] 읽기 실패: {e}")
        return jsonify({"status": "failed", "reason": "read_error",
                        "message": "유저 매뉴얼 파일을 읽지 못했습니다. 잠시 후 다시 시도해 주세요."}), 500
    return jsonify({"status": "success", "markdown": text, "updated_at": int(mtime)})
