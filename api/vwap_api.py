import os
import time
import logging
import threading
from flask import Blueprint, request, jsonify, render_template, make_response, redirect
from functools import wraps
from core.vwap.config_manager import VwapConfigManager, run_state_keys
from core.vwap.bot import VWAPBot, PROJECT_ROOT
from core.vwap.crypto import VwapCrypto
from core.vwap.broker import TossBroker
from core.vwap import events as vwap_events
from core.vwap import replay as vwap_replay
from core.vwap import config_guard
from core.vwap import login_sessions
from core.vwap.trade_metrics import count_exits, win_rate_pct
from api import auth as butler_auth
from api import login_throttle as login_throttle_mod
from api import reauth as butler_reauth

logger = logging.getLogger("vwap_bot")

vwap_bp = Blueprint('vwap', __name__, template_folder='templates')

# 전역 트레이딩 봇 인스턴스 생성 (가상 봇 3개 다중화, 실제 봇 이중화)
virtual_bots = {
    "VIRTUAL_1": VWAPBot("VIRTUAL_1"),
    "VIRTUAL_2": VWAPBot("VIRTUAL_2"),
    "VIRTUAL_3": VWAPBot("VIRTUAL_3")
}
virtual_bot = virtual_bots["VIRTUAL_1"]  # 하위 호환용 매핑
real_bot = VWAPBot("REAL")
# /api/reset-trades 가 초기화할 수 있는 모드(대시보드 버튼: REAL, VIRTUAL_1~3). 그 외는 400.
RESET_TRADES_MODES = frozenset({"REAL", *virtual_bots})

# (3단계 Phase C) 섀도우: REAL 주기가 끝날 때마다 훅으로 같은 봉·같은 설정의 가상 봇을 동기 1회 실행(Q1(a): REAL 과 함께만 동작).
# shadow_enabled 는 등록 시점이 아니라 훅 안에서 매 주기 확인하므로 설정 변경이 곧바로 반영됩니다.
# (SR-3) 섀도우 초기화가 어떤 이유로 실패해도 REAL 자동 복구(restore_active_bots)는 반드시 진행되어야 하므로 격리합니다.
# 실패 시 shadow_runner=None → 섀도우 API 는 503(shadow_unavailable), REAL 은 섀도우 없이 평소대로 동작.
# shadow 모듈 import 자체도 이 블록 안에서 합니다(import 실패가 vwap_api 전체 로드·restore_active_bots 를 막지 않도록). 실패 시 vwap_shadow=None.
try:
    from core.vwap import shadow as vwap_shadow
    shadow_runner = vwap_shadow.ShadowRunner()
    real_bot.add_post_cycle_hook("shadow", shadow_runner.hook)
except Exception as _e:  # pragma: no cover - 방어 코드
    vwap_shadow = None
    shadow_runner = None
    logger.error(f"[섀도우] 초기화 실패 — 섀도우 없이 REAL 진행: {_e!r}")

# 실제 자산 실시간 데이터 캐시 (조회 버튼을 누를 때만 업데이트)
real_assets_cache = {
    "cash": 0.0,
    "stock_value": 0.0,
    "holdings": {},
    "unrealized_pnl": 0.0,
    "total_purchase_val": 0.0,
    "last_updated": ""
}


def restore_active_bots():
    """서버 기동 시 이전에 가동 중이었던 봇들을 안전하게 자동 복구(재시작)시킵니다.

    (ADR-0016) 자동정지 기록(<mode>_auto_stop)이 남아 있는 봇은 is_running 값과 무관하게 켜지 않습니다.
    정상이라면 자동정지 때 is_running 도 함께 False 로 저장되므로, 이 검사는 두 값이 어긋난 경우의 안전장치입니다.
    정지 상태인 봇에는 마지막 자동정지 사유를 대시보드에 표시합니다."""
    try:
        config = VwapConfigManager.load_config()
        bots = [(m, virtual_bots[m]) for m in ["VIRTUAL_1", "VIRTUAL_2", "VIRTUAL_3"]] + [("REAL", real_bot)]
        for mode, bot in bots:
            prefix = mode.lower()
            auto_stop = config.get(f"{prefix}_auto_stop")
            if config.get(f"{prefix}_is_running", False):
                if auto_stop:
                    logger.warning(f"⛔ [서버 초기화] {mode} 봇은 자동정지 기록이 있어 자동 복구하지 않습니다: "
                                   f"{VWAPBot.auto_stop_note(auto_stop) or auto_stop!r}")
                else:
                    # (ADR-0018) 설정 값이 틀려 있어도 켠다: 봇이 신규 매수는 막고 보유 주식의 손절은 계속 지킨다
                    logger.info(f"🔄 [서버 초기화] {mode} 봇 자동 복구를 시작합니다...")
                    bot.start()
            if auto_stop:
                bot.restore_stop_note(auto_stop)
    except Exception as e:
        logger.error(f"❌ [서버 초기화] 봇 자동 복구 실패: {e}")


# 블루프린트 로드 시 1회 자동 실행
restore_active_bots()

# (3단계) 서버 재시작 전의 리플레이 자식 프로세스 작업이 running 으로 남아 있으면 failed("server_restarted")로 정리
try:
    vwap_replay.recover_on_startup()
except Exception as _e:
    logger.error(f"[서버 초기화] 리플레이 작업 정리 실패(무시): {_e}")


# (ADR-0011 D9) 로그인 시도 제한 상태(프로세스 메모리, 재시작 시 초기화). 테스트는 이 객체를 고정 시계 인스턴스로 바꿔 끼운다.
login_throttle = login_throttle_mod.LoginThrottle()

# (ADR-0018) START/STOP 요청을 한 번에 하나씩 처리한다(저장과 스레드 시작·정지 사이에 다른 요청이 끼어들지 않게).
_control_lock = threading.Lock()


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


@vwap_bp.route('/')
def vwap_home():
    """로그인 상태면 대시보드를, 아니면 로그인 게이트웨이 화면을 서빙합니다."""
    token = request.cookies.get('vwap_session', '')
    if VwapCrypto.verify_session_token(token):
        # (ADR-0011) 비공개 페이지에서 로그인하러 왔으면 원래 페이지로 돌려보낸다. 로그인 화면은 성공 시 reload 하므로
        # 같은 URL(/vwap/?next=...)이 세션과 함께 다시 들어와 여기서 리다이렉트된다.
        nxt = butler_auth.safe_next(request.args.get('next'))
        if nxt:
            return redirect(nxt)
        return render_template('vwap_dashboard.html')
    return render_template('vwap_login.html')


@vwap_bp.route('/login', methods=['POST'])
def vwap_login():
    """Admin 비밀번호를 검증하여 암호화된 세션 토큰 쿠키를 발급합니다."""
    # (ADR-0011 D9) 시도 제한: 잠겨 있으면 비밀번호를 검사하지 않고 429 (올바른 비밀번호여도 마찬가지)
    key = login_throttle_mod.client_key(request.headers, request.remote_addr)
    allowed, retry_after, ticket = login_throttle.acquire(key, exempt_global=butler_auth.is_direct_local_request())
    if not allowed:
        resp = jsonify({"status": "failed", "reason": "too_many_attempts", "retry_after": retry_after})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    data = request.get_json(silent=True)
    password = data.get('password', '') if isinstance(data, dict) else ''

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


@vwap_bp.route('/api/status', methods=['GET'])
@admin_required
def api_get_status():
    """가상/실제 봇의 실시간 상태 캐시 및 성과 지표(ROI 등)를 계산하여 반환합니다."""
    config = VwapConfigManager.load_config()
    
    # 1. 가상 자산 메트릭스 산출 (3개 가상 봇 개별 계산 및 요약 합산)
    metrics_v_all = {}
    v_total_initial = 0.0
    v_total_asset_sum = 0.0
    v_total_cash_sum = 0.0
    v_total_stock_sum = 0.0
    v_total_trades_sum = 0
    v_total_win_trades_sum = 0
    v_total_closed_sum = 0
    
    for v_mode in ["VIRTUAL_1", "VIRTUAL_2", "VIRTUAL_3"]:
        v_idx = v_mode.lower()  # "virtual_1", "virtual_2", "virtual_3"
        v_bot = virtual_bots[v_mode]
        v_status = v_bot.get_status()
        v_trades = VwapConfigManager.load_trades(v_mode)
        v_initial = config_guard.safe_number(config.get(f"{v_idx}_initial_balance", 10000000.0))
        
        v_cash = v_status["cash"]
        v_holdings = v_status["holdings"]
        v_ticker = v_status["ticker"]
        
        v_stock_val = 0.0
        v_holding_info = v_holdings.get(v_ticker)
        if v_holding_info:
            v_stock_val = float(v_holding_info["qty"]) * v_status["current_price"]
            
        v_total_asset = v_cash + v_stock_val
        v_roi = ((v_total_asset - v_initial) / v_initial) * 100.0 if v_initial > 0 else 0.0
        v_unrealized_pnl = 0.0
        if v_holding_info:
            v_unrealized_pnl = (v_status["current_price"] - float(v_holding_info["entry_price"])) * float(v_holding_info["qty"])
            
        v_total_trades = len(v_trades)
        v_wins, v_closed = count_exits(v_trades)  # 승률 분모 = 청산 건수 (매수 기록 제외)
        
        metrics_v_all[v_idx] = {
            "initial_balance": round(v_initial, 2),
            "total_asset": round(v_total_asset, 2),
            "cash": round(v_cash, 2),
            "stock_value": round(v_stock_val, 2),
            "unrealized_pnl": round(v_unrealized_pnl, 2),
            "roi": round(v_roi, 2),
            "win_rate": round(win_rate_pct(v_wins, v_closed), 2),
            "closed_trades": v_closed,
            "total_trades": v_total_trades,
            "recent_trades": v_trades[-30:]
        }
        
        v_total_initial += v_initial
        v_total_asset_sum += v_total_asset
        v_total_cash_sum += v_cash
        v_total_stock_sum += v_stock_val
        v_total_trades_sum += v_total_trades
        v_total_win_trades_sum += v_wins
        v_total_closed_sum += v_closed

    # 종합 가상 잔고 메트릭스
    v_total_roi = ((v_total_asset_sum - v_total_initial) / v_total_initial) * 100.0 if v_total_initial > 0 else 0.0
    metrics_v_summary = {
        "initial_balance": round(v_total_initial, 2),
        "total_asset": round(v_total_asset_sum, 2),
        "cash": round(v_total_cash_sum, 2),
        "stock_value": round(v_total_stock_sum, 2),
        "roi": round(v_total_roi, 2),
        "win_rate": round(win_rate_pct(v_total_win_trades_sum, v_total_closed_sum), 2),
        "closed_trades": v_total_closed_sum,
        "total_trades": v_total_trades_sum
    }

    # 하위 호환을 위해 virtual 필드는 VIRTUAL_1 데이터를 매핑
    metrics_virtual = metrics_v_all["virtual_1"]

    # 2. 실제 자산 메트릭스 산출 (Toss API 실시간 연동)
    r_status = real_bot.get_status()
    r_trades = VwapConfigManager.load_trades("REAL")
    r_initial = config_guard.safe_number(config.get("real_initial_balance", 10000000.0))
    
    # API 자격증명 등록 여부 확인
    api_active = bool(config.get("toss_client_id") and config.get("toss_client_secret"))
    
    global real_assets_cache
    
    # refresh_real 파라미터가 명시적으로 들어왔을 때만 Toss API 실시간 갱신 실행
    refresh_real = request.args.get('refresh_real', 'false').lower() == 'true'
    
    if api_active and (refresh_real or not real_assets_cache["last_updated"]):
        # 실시간 자산 조회를 위해 TossBroker 활용
        try:
            # 기존 봇의 브로커가 있으면 재사용, 없으면 임시 생성
            broker = real_bot.real_broker
            if not broker:
                broker = TossBroker(
                    client_id=config["toss_client_id"],
                    client_secret=config["toss_client_secret"],
                    account_seq=config["toss_account_seq"]
                )
            
            # API 키가 가짜가 아닌 경우에만 실제 계좌 조회 시도
            if not broker.mock_mode:
                balance = broker.get_balance()
                r_cash = balance["cash"]
                r_stock_val = 0.0
                r_unrealized_pnl = 0.0
                total_purchase_val = 0.0
                r_holdings = {}
                
                # 실제 보유 종목들의 시세를 일괄적으로 받아와 평가금액 계산
                tickers = list(balance["holdings"].keys())
                prices_map = broker.get_current_prices(tickers)
                
                for ticker, info in balance["holdings"].items():
                    current_price = prices_map.get(ticker, 0.0)
                    if current_price <= 0 and r_status["ticker"] == ticker:
                        current_price = r_status["current_price"]
                    
                    qty = float(info["qty"])
                    entry_price = float(info["entry_price"])
                    eval_val = qty * current_price
                    purchase_val = qty * entry_price
                    pnl = (current_price - entry_price) * qty
                    
                    r_holdings[ticker] = {
                        "qty": round(qty, 4),
                        "entry_price": round(entry_price, 2),
                        "eval_value": round(eval_val, 2),
                        "pnl": round(pnl, 2),
                        "roi": round((pnl / (entry_price * qty) * 100.0) if entry_price > 0 else 0.0, 2)
                    }
                    r_stock_val += eval_val
                    r_unrealized_pnl += pnl
                    total_purchase_val += purchase_val
                
                # 캐시 갱신
                real_assets_cache["cash"] = r_cash
                real_assets_cache["stock_value"] = r_stock_val
                real_assets_cache["holdings"] = r_holdings
                real_assets_cache["unrealized_pnl"] = r_unrealized_pnl
                real_assets_cache["total_purchase_val"] = total_purchase_val
                real_assets_cache["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            else:
                # Mock 모드 폴백: 설정 캐시 활용
                api_active = False
                r_cash = r_status["cash"]
                r_holdings = r_status["holdings"]
                r_stock_val = 0.0
                for t, info in r_holdings.items():
                    r_stock_val += float(info["qty"]) * r_status["current_price"]
                
                real_assets_cache["cash"] = r_cash
                real_assets_cache["stock_value"] = r_stock_val
                real_assets_cache["holdings"] = r_holdings
                real_assets_cache["unrealized_pnl"] = 0.0
                real_assets_cache["total_purchase_val"] = 0.0
                real_assets_cache["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        except Exception as e:
            logger.error(f"[api_status] 실제 자산 조회 에러: {e}")
            if refresh_real:
                return jsonify({"status": "failed", "reason": str(e)}), 500
            api_active = False
            r_cash = r_status["cash"]
            r_holdings = r_status["holdings"]
            r_stock_val = 0.0
            for t, info in r_holdings.items():
                r_stock_val += float(info["qty"]) * r_status["current_price"]
            
            real_assets_cache["cash"] = r_cash
            real_assets_cache["stock_value"] = r_stock_val
            real_assets_cache["holdings"] = r_holdings
            real_assets_cache["unrealized_pnl"] = 0.0
            real_assets_cache["total_purchase_val"] = 0.0
            real_assets_cache["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")

    # 캐시에서 자산 값 반환
    r_cash = real_assets_cache["cash"]
    r_stock_val = real_assets_cache["stock_value"]
    r_holdings = real_assets_cache["holdings"]
    r_unrealized_pnl = real_assets_cache["unrealized_pnl"]
    total_purchase_val = real_assets_cache["total_purchase_val"]
        
    r_total_asset = r_cash + r_stock_val
    # 실제 보유 종목들의 평단가 대비 실질 수익률 역계산
    r_roi = (r_unrealized_pnl / total_purchase_val * 100.0) if total_purchase_val > 0 else 0.0
    
    # 봇 전용 성과 연산 (REAL)
    r_bot_realized_pnl = sum(float(t.get("pnl", 0.0)) for t in r_trades)
    r_bot_unrealized_pnl = 0.0
    bot_ticker = config.get("real_ticker", "AAPL")
    if not isinstance(bot_ticker, str):
        bot_ticker = ""
    
    bot_qty = 0.0
    bot_entry = 0.0
    bot_curr = r_status.get("current_price", 0.0)
    
    if api_active and 'broker' in locals() and broker and not broker.mock_mode:
        try:
            live_holdings = broker.get_balance().get("holdings", {})
            if bot_ticker in live_holdings:
                bot_qty = float(live_holdings[bot_ticker].get("qty", 0.0))
                bot_entry = float(live_holdings[bot_ticker].get("entry_price", 0.0))
                price_temp = broker.get_current_price(bot_ticker)
                if price_temp > 0:
                    bot_curr = price_temp
        except Exception:
            pass
            
    if bot_qty <= 0 and bot_ticker in r_status.get("holdings", {}):
        h_info = r_status["holdings"][bot_ticker]
        bot_qty = float(h_info.get("qty", 0.0))
        bot_entry = float(h_info.get("entry_price", 0.0))
        
    if bot_qty > 0 and bot_entry > 0:
        r_bot_unrealized_pnl = (bot_curr - bot_entry) * bot_qty
        
    r_bot_pnl = r_bot_realized_pnl + r_bot_unrealized_pnl
    r_bot_roi = (r_bot_pnl / r_initial) * 100.0 if r_initial > 0 else 0.0

    r_total_trades = len(r_trades)
    r_wins, r_closed = count_exits(r_trades)
    
    metrics_real = {
        "initial_balance": round(r_initial, 2),
        "total_asset": round(r_total_asset, 2),
        "cash": round(r_cash, 2),
        "stock_value": round(r_stock_val, 2),
        "unrealized_pnl": round(r_unrealized_pnl, 2),
        "roi": round(r_roi, 2),
        "win_rate": round(win_rate_pct(r_wins, r_closed), 2),
        "closed_trades": r_closed,
        "total_trades": r_total_trades,
        "recent_trades": r_trades[-30:],
        "api_active": api_active and not (real_bot.real_broker and real_bot.real_broker.mock_mode),
        "holdings": r_holdings,
        "bot_pnl": round(r_bot_pnl, 2),
        "bot_roi": round(r_bot_roi, 2),
        "bot_realized_pnl": round(r_bot_realized_pnl, 2),
        "bot_unrealized_pnl": round(r_bot_unrealized_pnl, 2)
    }

    return jsonify({
        "status": "success",
        "virtual_bot": virtual_bots["VIRTUAL_1"].get_status(),  # 하위 호환용
        "virtual_bots": {
            "VIRTUAL_1": virtual_bots["VIRTUAL_1"].get_status(),
            "VIRTUAL_2": virtual_bots["VIRTUAL_2"].get_status(),
            "VIRTUAL_3": virtual_bots["VIRTUAL_3"].get_status()
        },
        "real_bot": r_status,
        "metrics": {
            "virtual": metrics_virtual,
            "virtual_1": metrics_v_all["virtual_1"],
            "virtual_2": metrics_v_all["virtual_2"],
            "virtual_3": metrics_v_all["virtual_3"],
            "virtual_summary": metrics_v_summary,
            "real": metrics_real
        }
    })


# --- 설정 값 형변환 (api_config POST) ---
# 3단계 설정 키는 접미어 추측 대신 명시적 집합으로 처리합니다. (bool 키가 else 분기로 빠지면 "False" 문자열이 저장되어
# 나중에 truthy 로 읽히는 문제가 있었음 — QA 지적)
_BOOL_STAGE3_KEYS = {"shadow_enabled", "bars_store_enabled"}
_FLOAT_STAGE3_RANGES = {            # 키 -> (최소, 최대)
    "shadow_fee_roundtrip_pct": (0.0, 5.0),
    "shadow_price_tolerance_pct": (0.0, 5.0),
}
_INT_STAGE3_RANGES = {"replay_timeout_sec": (10, 3600)}


def _to_bool(val):
    if isinstance(val, str):
        return val.strip().lower() == "true"   # "1"/"yes"/"on"/"y" 는 False (이전 _cast_config_value 동작과 동일)
    return bool(val)


def _cast_config_value(key, val):
    """설정 키에 맞는 타입으로 변환합니다. 변환 불가/범위 밖이면 ValueError."""
    if key in _BOOL_STAGE3_KEYS:
        return _to_bool(val)
    if key in _FLOAT_STAGE3_RANGES:
        lo, hi = _FLOAT_STAGE3_RANGES[key]
        f = float(val)
        if not lo <= f <= hi:
            raise ValueError(f"{key} 는 {lo}~{hi} 사이여야 합니다.")
        return f
    if key in _INT_STAGE3_RANGES:
        lo, hi = _INT_STAGE3_RANGES[key]
        f = float(val)
        if not f.is_integer() or not lo <= f <= hi:
            raise ValueError(f"{key} 는 {lo}~{hi} 사이 정수여야 합니다.")
        return int(f)
    if config_guard.is_guarded(key):   # (ADR-0018) 매매 설정: 봇과 같은 기준으로 범위·형식 검사
        return config_guard.check_value(key, val)
    if any(suffix in key for suffix in ["use_adx_filter", "use_rsi_filter", "use_vwap_band", "discord_notify"]):
        return _to_bool(val)
    return "" if val is None else str(val)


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


@vwap_bp.route('/api/config', methods=['GET', 'POST'])
@admin_required
def api_config():
    """트레이딩 봇의 설정을 조회하거나 수정합니다."""
    if request.method == 'GET':
        config = VwapConfigManager.load_config()
        
        # 민감 정보 마스킹하여 보안 강화
        masked_config = config.copy()
        masked_config.pop(config_guard.LOAD_ERROR_KEY, None)
        if masked_config.get("toss_client_secret"):
            masked_config["toss_client_secret"] = _mask_secret(masked_config["toss_client_secret"])
        if masked_config.get("toss_account_seq"):
            masked_config["toss_account_seq"] = _mask_secret(masked_config["toss_account_seq"])
            
        # 비밀번호 해시는 외부로 절대 노출 금지
        masked_config.pop("admin_password_hash", None)
        return jsonify({"status": "success", "config": masked_config})

    # POST (설정 업데이트)
    new_data = request.get_json() or {}
    if not isinstance(new_data, dict):
        return _invalid("설정 저장 요청의 형식이 올바르지 않습니다.")
    
    # 가상 및 실제 설정을 모두 처리할 수 있도록 리스트 정의
    allowed_keys = [
        # 공통
        "toss_client_id", "max_daily_loss_limit",
        
        # 가상(VIRTUAL)용 키 - 하위 호환용
        "virtual_ticker", "virtual_market", "virtual_interval", "virtual_n_percent", 
        "virtual_m_percent", "virtual_x_percent", "virtual_k_percent", "virtual_initial_balance", 
        "virtual_max_daily_loss_limit", "virtual_reset_time", "virtual_start_time", "virtual_use_adx_filter", 
        "virtual_adx_period", "virtual_adx_threshold", "virtual_use_rsi_filter", 
        "virtual_rsi_period", "virtual_rsi_threshold", "virtual_use_vwap_band", 
        "virtual_vwap_band_sigma",
        
        # 가상 1(VIRTUAL_1)용 키
        "virtual_1_ticker", "virtual_1_market", "virtual_1_interval", "virtual_1_n_percent", 
        "virtual_1_m_percent", "virtual_1_x_percent", "virtual_1_k_percent", "virtual_1_initial_balance", 
        "virtual_1_max_daily_loss_limit", "virtual_1_reset_time", "virtual_1_start_time", "virtual_1_use_adx_filter", 
        "virtual_1_adx_period", "virtual_1_adx_threshold", "virtual_1_use_rsi_filter", 
        "virtual_1_rsi_period", "virtual_1_rsi_threshold", "virtual_1_use_vwap_band", 
        "virtual_1_vwap_band_sigma",

        # 가상 2(VIRTUAL_2)용 키
        "virtual_2_ticker", "virtual_2_market", "virtual_2_interval", "virtual_2_n_percent", 
        "virtual_2_m_percent", "virtual_2_x_percent", "virtual_2_k_percent", "virtual_2_initial_balance", 
        "virtual_2_max_daily_loss_limit", "virtual_2_reset_time", "virtual_2_start_time", "virtual_2_use_adx_filter", 
        "virtual_2_adx_period", "virtual_2_adx_threshold", "virtual_2_use_rsi_filter", 
        "virtual_2_rsi_period", "virtual_2_rsi_threshold", "virtual_2_use_vwap_band", 
        "virtual_2_vwap_band_sigma",

        # 가상 3(VIRTUAL_3)용 키
        "virtual_3_ticker", "virtual_3_market", "virtual_3_interval", "virtual_3_n_percent", 
        "virtual_3_m_percent", "virtual_3_x_percent", "virtual_3_k_percent", "virtual_3_initial_balance", 
        "virtual_3_max_daily_loss_limit", "virtual_3_reset_time", "virtual_3_start_time", "virtual_3_use_adx_filter", 
        "virtual_3_adx_period", "virtual_3_adx_threshold", "virtual_3_use_rsi_filter", 
        "virtual_3_rsi_period", "virtual_3_rsi_threshold", "virtual_3_use_vwap_band", 
        "virtual_3_vwap_band_sigma",
        
        # 실제(REAL)용 키
        "real_ticker", "real_market", "real_interval", "real_n_percent", 
        "real_m_percent", "real_x_percent", "real_k_percent", "real_initial_balance", 
        "real_max_daily_loss_limit", "real_reset_time", "real_start_time", "real_use_adx_filter", 
        "real_adx_period", "real_adx_threshold", "real_use_rsi_filter", 
        "real_rsi_period", "real_rsi_threshold", "real_use_vwap_band", 
        "real_vwap_band_sigma",

        # Discord 알림 (실거래 / 가상봇 공통)
        "real_discord_notify", "virtual_discord_notify",

        # 3단계(섀도우/리플레이/봉 적재) — 설계 §7
        "shadow_enabled", "bars_store_enabled", "shadow_fee_roundtrip_pct",
        "shadow_price_tolerance_pct", "replay_timeout_sec"
    ]
    
    # 1) 형식·범위 검사 — 한 항목이라도 틀리면 아무것도 저장하지 않고, 틀린 항목을 모두 알려 준다
    changes, errors = {}, []
    for key in allowed_keys:
        if key in new_data:
            try:
                changes[key] = _cast_config_value(key, new_data[key])
            except config_guard.ConfigValueError as e:
                errors.append(str(e))
            except (TypeError, ValueError, OverflowError) as e:  # 섀도우·리플레이 항목: 파이썬 오류 문구면 항목 이름을 붙인다
                errors.append(str(e) if key in str(e) else f"{key}: 숫자로 입력해 주세요.")
    if errors:
        logger.warning(f"설정 저장 입력 오류: {' / '.join(errors)}")
        return _invalid("\n".join(errors))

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
    response = jsonify({"status": "success", "message": "설정이 성공적으로 저장되었습니다."})
    if new_pw:
        logger.warning("[로그인] admin 비밀번호가 변경되어 다른 모든 로그인을 해제했습니다.")
        butler_auth.set_session_cookie(response, VwapCrypto.generate_session_token("admin"))
    return response


def _start_bot(bot, mode: str):
    """START 처리 (_control_lock 안에서 호출).
    (ADR-0018) '가동 중' 저장을 스레드 시작보다 먼저 끝낸다. 시작하자마자 스레드가 죽어 자동정지 기록을 남기면 그 기록이
    마지막 저장이 되므로 덮이지 않는다. 시작하지 못하면 저장을 원래 값으로 되돌린다."""
    # 이미 가동 중이면 파일을 건드리지 않는다: 패닉 청산 중인 봇이 방금 남긴 자동정지 기록을 지우면 안 된다(ADR-0017)
    if bot.running:
        return jsonify({"status": "failed", "message": f"{mode} 봇이 이미 실행 중입니다."})

    config = VwapConfigManager.load_config()
    problems = config_guard.find_problems(config, mode)
    if problems:
        logger.warning(f"[{mode}] 설정 값 오류로 시작 거부: {' / '.join(problems)}")
        return jsonify({"status": "failed", "reason": "invalid_config",
                        "message": "설정 값이 잘못돼 봇을 시작하지 않았습니다.\n" + "\n".join(problems)}), 400

    bot.forget_crash_record()
    if not VwapConfigManager.set_run_state(mode, True, auto_stop=None):
        return jsonify({"status": "failed", "reason": "save_failed",
                        "message": "가동 상태를 파일에 저장하지 못해 봇을 시작하지 않았습니다. 저장 공간과 로그를 확인해 주세요."}), 500

    error = None
    try:
        success = bot.start()
    except Exception as e:
        success, error = False, e
        logger.error(f"[{mode}] 봇 시작 실패: {e!r}")
    if success:
        return jsonify({"status": "success", "message": f"{mode} 트레이딩 봇이 작동하기 시작했습니다."})

    run_key, stop_key = run_state_keys(mode)
    if not VwapConfigManager.set_run_state(mode, bool(config.get(run_key)), auto_stop=config.get(stop_key)):
        logger.error(f"[{mode}] 가동 상태 되돌리기 실패 — 서버 재시작 시 봇이 켜질 수 있습니다.")
    if error is None:
        return jsonify({"status": "failed", "message": f"{mode} 봇이 이미 실행 중입니다."})
    bot.get_status()  # 스레드 없이 '가동 중'으로 남은 상태를 자동정지로 정리(ADR-0017 D3)
    return jsonify({"status": "failed", "reason": "start_failed",
                    "message": f"{mode} 봇을 시작하지 못했습니다. 잠시 후 다시 시도하고, 계속되면 로그를 확인해 주세요."}), 500


@vwap_bp.route('/api/control', methods=['POST'])
@admin_required
def api_control():
    """백그라운드 봇을 시작하거나 정지시킵니다."""
    data = request.get_json() or {}
    action = data.get('action', '')
    mode = data.get('mode', 'VIRTUAL_1').upper()
    if mode == "VIRTUAL":
        mode = "VIRTUAL_1"
    
    if mode == "REAL":
        target_bot = real_bot
    elif mode in virtual_bots:
        target_bot = virtual_bots[mode]
    else:
        return jsonify({"status": "failed", "reason": "invalid_mode"}), 400
    
    # (ADR-0016) 실행 상태는 이 봇의 두 키(<mode>_is_running, <mode>_auto_stop)만 원자적으로 저장합니다.
    # 사용자가 START/STOP 을 누르면 이전 자동정지 기록은 지웁니다(사유를 확인하고 직접 조작한 것으로 봄).
    if action == 'start':
        with _control_lock:
            return _start_bot(target_bot, mode)

    elif action == 'stop':
        with _control_lock:
            success = target_bot.stop()
            if success and not VwapConfigManager.set_run_state(mode, False, auto_stop=None):
                logger.error(f"[{mode}] 정지 상태 저장 실패 — 서버 재시작 시 봇이 다시 켜질 수 있습니다.")
        msg = f"{mode} 트레이딩 봇이 중지되었습니다." if success else f"{mode} 봇이 실행 중이 아닙니다."
        return jsonify({"status": "success" if success else "failed", "message": msg})
        
    return jsonify({"status": "failed", "reason": "invalid_action"}), 400


@vwap_bp.route('/api/logs', methods=['GET'])
@admin_required
def api_get_logs():
    """선택한 모드의 트레이딩 봇 로그 파일의 최근 100줄을 스트리밍 형태로 반환합니다."""
    mode = request.args.get('mode', 'VIRTUAL_1').upper()
    if mode == "VIRTUAL":
        mode = "VIRTUAL_1"
    if mode not in vwap_events.VALID_MODES:  # mode 가 로그 파일 경로에 들어가므로 허용 목록만(경로 조작 방지)
        return jsonify({"status": "failed", "reason": "invalid_mode"}), 400
    log_path = os.path.join(PROJECT_ROOT, f"trading_bot_{mode.lower()}.log")
    
    if not os.path.exists(log_path):
        return jsonify({"status": "success", "logs": "로그 기록이 없습니다."})
        
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
            
        recent_lines = lines[-100:]
        logs_text = "".join(recent_lines)
        return jsonify({"status": "success", "logs": logs_text})
    except Exception as e:
        return jsonify({"status": "failed", "reason": str(e)})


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


EVENTS_LIMIT_MAX = 500


@vwap_bp.route('/api/events', methods=['GET'])
@admin_required
def api_get_events():
    """봇 이벤트 로그(data/vwap_events_{mode}.jsonl)를 최신순으로 반환합니다.

    Query:
      mode  : REAL | VIRTUAL_1 | VIRTUAL_2 | VIRTUAL_3 | VIRTUAL_SHADOW (VIRTUAL 은 VIRTUAL_1 로 취급, 기본 REAL)
      limit : 기본 100, 1~500 로 보정
      types : 쉼표 구분 이벤트 종류 필터 (예: FILL,STOP_LOSS). 생략 시 전체
    Returns: {"status": "success", "mode": "REAL", "events": [최신순 이벤트...]}
    """
    mode = vwap_events.normalize_mode(request.args.get('mode', 'REAL'))
    if mode not in vwap_events.VALID_MODES:
        return jsonify({"status": "failed", "reason": "invalid_mode"}), 400
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, EVENTS_LIMIT_MAX))
    types_raw = request.args.get('types', '') or ''
    types = [t.strip().upper() for t in types_raw.split(',') if t.strip()]
    try:
        events = vwap_events.read_events(mode, limit=limit, types=types or None)
        return jsonify({"status": "success", "mode": mode, "events": events})
    except Exception as e:
        logger.error(f"[api_events] 이벤트 조회 실패: {e}")
        return jsonify({"status": "failed", "reason": "read_failed"}), 500


@vwap_bp.route('/api/backtest', methods=['POST'])
@admin_required
def api_run_backtest():
    """토스 API 과거 봉 데이터를 활용해 백테스트를 실행하고 결과를 요약 반환합니다."""
    from core.vwap.backtester import VwapBacktester
    
    data = request.get_json(silent=True) or {}

    # 입력값 파싱/검증 (실패 시 400)
    try:
        ticker = str(data.get("ticker") or "").strip().upper()
        if not ticker:
            raise ValueError("종목코드를 입력해주세요.")
        interval = data.get("interval", "1m")
        n_percent = float(data.get("n_percent", 1.0))
        m_percent = float(data.get("m_percent", 1.0))
        x_percent = float(data.get("x_percent", 2.0))
        k_percent = float(data.get("k_percent", 10.0))
        use_adx_filter = bool(data.get("use_adx_filter", False))
        adx_threshold = float(data.get("adx_threshold", 25.0))
        use_rsi_filter = bool(data.get("use_rsi_filter", False))
        rsi_threshold = float(data.get("rsi_threshold", 30.0))
        use_vwap_band = bool(data.get("use_vwap_band", False))
        vwap_band_sigma = float(data.get("vwap_band_sigma", 2.0))

        config = VwapConfigManager.load_config()
        initial_balance = float(data.get("initial_balance", config.get("real_initial_balance", 10000000.0)))
    except (TypeError, ValueError) as e:
        logger.warning(f"백테스트 입력 오류: {e}")
        msg = str(e) if "종목코드" in str(e) else "입력값이 올바르지 않습니다. 숫자 항목(비율/초기 자금 등)을 확인해주세요."
        return jsonify({"status": "failed", "message": msg}), 400

    try:
        from core.vwap.broker import TossBroker
        toss = TossBroker(
            client_id=config["toss_client_id"],
            client_secret=config["toss_client_secret"],
            account_seq=config["toss_account_seq"]
        )

        logger.info(f"⚡ [{ticker}] 백테스트 연산 시작 요청 접수...")
        result = VwapBacktester.run(
            toss, ticker, interval, n_percent, m_percent, x_percent, initial_balance,
            k_percent=k_percent,
            use_adx_filter=use_adx_filter, adx_threshold=adx_threshold,
            use_rsi_filter=use_rsi_filter, rsi_threshold=rsi_threshold,
            use_vwap_band=use_vwap_band, vwap_band_sigma=vwap_band_sigma
        )
        return jsonify({"status": "success", "result": result})
    except Exception as e:
        # 캔들 부족(백테스터가 던지는 ValueError)만 입력/데이터 오류(400)로 분류.
        # requests 계열(JSONDecodeError 등 ValueError 하위 포함)은 외부 API 오류로 502 처리.
        import requests as _requests
        if isinstance(e, _requests.exceptions.RequestException):
            logger.error(f"백테스트 외부 API 오류: {e!r}")
            return jsonify({"status": "failed", "message": "시세 서버(토스) 응답 처리에 실패했습니다. 잠시 후 다시 시도해주세요."}), 502
        if isinstance(e, ValueError) and "캔들 데이터가 충분하지 않습니다" in str(e):
            logger.warning(f"백테스트 데이터 부족: {e}")
            return jsonify({"status": "failed", "message": str(e)}), 400
        logger.error(f"백테스트 연산 실패: {e!r}")
        return jsonify({"status": "failed", "message": "백테스트 중 서버 오류가 발생했습니다. API 자격 증명/호출 한도를 확인한 뒤 다시 시도해주세요."}), 500


@vwap_bp.route('/api/replay', methods=['POST'])
@admin_required
def api_replay_start():
    """현재 REAL 설정 스냅샷으로 원클릭 리플레이 작업을 시작합니다(별도 프로세스에서 계산).

    Body(모두 선택): {"days": 10, "interval": "1m", "fee_roundtrip_pct": 0.2,
                      "slippage_roundtrip_pct": 0.05, "limit_fill_buffer_pct": 0.0}
    202 {"status":"accepted","job_id"} / 409 {"status":"failed","reason":"job_running","job_id"} /
    400 {"status":"failed","reason":"invalid_params","message"}
    """
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"status": "failed", "reason": "invalid_params", "message": "요청 본문은 JSON 객체여야 합니다."}), 400
    config = VwapConfigManager.load_config()
    try:
        params = vwap_replay.make_params(
            config,
            days=data.get("days", 10),
            interval=data.get("interval") or None,
            fee_roundtrip_pct=data.get("fee_roundtrip_pct", 0.2),
            slippage_roundtrip_pct=data.get("slippage_roundtrip_pct", 0.05),
            limit_fill_buffer_pct=data.get("limit_fill_buffer_pct", 0.0),
        )
    except ValueError as e:
        return jsonify({"status": "failed", "reason": "invalid_params", "message": str(e)}), 400
    try:
        timeout_sec = float(config.get("replay_timeout_sec", vwap_replay.DEFAULT_TIMEOUT_SEC))
    except (TypeError, ValueError):
        timeout_sec = vwap_replay.DEFAULT_TIMEOUT_SEC
    try:
        job_id = vwap_replay.start_job(params, timeout_sec=timeout_sec)
    except vwap_replay.JobRunning as e:
        return jsonify({"status": "failed", "reason": "job_running", "job_id": e.job_id}), 409
    except Exception as e:
        logger.error(f"[api_replay] 작업 시작 실패: {e!r}")
        return jsonify({"status": "failed", "reason": "start_failed", "message": "리플레이 작업을 시작하지 못했습니다."}), 500
    return jsonify({"status": "accepted", "job_id": job_id}), 202


@vwap_bp.route('/api/replay/latest', methods=['GET'])
@admin_required
def api_replay_latest():
    """가장 최근에 성공(done)한 리플레이 작업. 없으면 job: null."""
    try:
        return jsonify({"status": "success", "job": vwap_replay.latest_done_job()})
    except Exception as e:
        logger.error(f"[api_replay] latest 조회 실패: {e!r}")
        return jsonify({"status": "failed", "reason": "read_failed"}), 500


@vwap_bp.route('/api/replay/<job_id>', methods=['GET'])
@admin_required
def api_replay_get(job_id):
    """리플레이 작업 상태/결과. 없거나 형식이 틀린 job_id 는 404."""
    try:
        job = vwap_replay.get_job(job_id)
    except Exception as e:
        logger.error(f"[api_replay] 작업 조회 실패: {e!r}")
        return jsonify({"status": "failed", "reason": "read_failed"}), 500
    if job is None:
        return jsonify({"status": "failed", "reason": "not_found"}), 404
    return jsonify({"status": "success", "job": job})


@vwap_bp.route('/api/shadow/status', methods=['GET'])
@admin_required
def api_shadow_status():
    """섀도우 상태(REAL 을 따라가는 가상 봇). 응답: {"status":"success","shadow":{enabled, following, real_running,
    last_cycle_id, last_run_at, last_duration_ms, synced_at, sync_reason, ticker, session_date, position, cash,
    reason_code, reason_text, signal, halted, skip}}"""
    try:
        if shadow_runner is None:
            return jsonify({"status": "failed", "reason": "shadow_unavailable"}), 503
        config = VwapConfigManager.load_config()
        shadow = shadow_runner.status(real_running=real_bot.running, enabled=bool(config.get("shadow_enabled", True)))
        return jsonify({"status": "success", "shadow": shadow})
    except Exception as e:
        logger.error(f"[api_shadow] status 조회 실패: {e!r}")
        return jsonify({"status": "failed", "reason": "read_failed"}), 500


SHADOW_COMPARE_MAX_DAYS = 30


@vwap_bp.route('/api/shadow/compare', methods=['GET'])
@admin_required
def api_shadow_compare():
    """REAL vs 섀도우 비교. Query: days=1~30 (기본 7, 범위 밖·숫자 아님은 400).
    응답: {"status":"success","ticker","tickers","period","summary","pairs"} — ticker 는 UI 통화 판정용(6자리 숫자=₩, 그 외 $)."""
    raw = request.args.get('days', '7')
    try:
        days = int(str(raw).strip())
        if not 1 <= days <= SHADOW_COMPARE_MAX_DAYS:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"status": "failed", "reason": "invalid_params",
                        "message": f"days 는 1~{SHADOW_COMPARE_MAX_DAYS} 사이의 정수여야 합니다."}), 400
    if shadow_runner is None or vwap_shadow is None:
        return jsonify({"status": "failed", "reason": "shadow_unavailable"}), 503
    try:
        result = vwap_shadow.compare(days, config=VwapConfigManager.load_config())
        return jsonify({"status": "success", **result})
    except Exception as e:
        logger.error(f"[api_shadow] compare 실패: {e!r}")
        return jsonify({"status": "failed", "reason": "compare_failed"}), 500


@vwap_bp.route('/api/reset-trades', methods=['POST'])
@admin_required
def api_reset_trades():
    """선택한 모드의 거래 체결 이력을 초기화하고 봇의 가상 브로커 잔고를 리셋합니다."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    raw_mode = data.get('mode', 'VIRTUAL_1')
    mode = raw_mode.upper() if isinstance(raw_mode, str) else ""
    if mode == "VIRTUAL":
        mode = "VIRTUAL_1"
    # mode 는 거래기록 파일명(vwap_trades_<mode>.json)에 들어가므로 허용 목록 밖은 거부한다(경로 조작 방지).
    if mode not in RESET_TRADES_MODES:
        return jsonify({"status": "failed", "reason": "invalid_mode"}), 400

    try:
        VwapConfigManager.save_trades([], mode)
        
        # 가상 거래 기록 초기화인 경우 해당 봇의 virtual_broker 잔고 동기화 트리거
        if mode in virtual_bots:
            v_bot = virtual_bots[mode]
            if v_bot.virtual_broker:
                v_bot.virtual_broker._sync_balance_from_trades()
            
        logger.info(f"🗑️ {mode} 거래 기록 및 평가 잔고가 성공적으로 초기화되었습니다.")
        return jsonify({"status": "success", "message": f"{mode} 거래 내역 및 평가 잔고가 초기화되었습니다."})
    except Exception as e:
        logger.error(f"거래 기록 초기화 실패: {e}")
        return jsonify({"status": "failed", "reason": str(e)}), 500
