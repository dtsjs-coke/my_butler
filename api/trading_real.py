"""실거래 API (설계 9.2·12.3장, ADR-0024). `api/trading_api.py` 의 블루프린트에 붙입니다.

- 관리자 세션·출처·형식·크기 확인은 블루프린트의 before_request 가 합니다.
- 여기서는 확인하고 넘겨주기만 합니다. 매매와 주문은 core/trading/live_*.py 가 합니다.
- 시작, 다시 사기, 위험이 커지는 설정, 주문에 답하기·끝내기, 수량 맞추기, 봇에서 빼기는 비밀번호를 받습니다.
  멈추기와 팔기는 언제나 비밀번호 없이 됩니다. 비밀번호 값은 답과 로그에 넣지 않습니다.
- 바꾸는 요청은 다른 프로세스가 실거래를 돌리고 있으면 거절합니다(ensure_mine).
"""
import threading
import time

from api import reauth
from api.origin_guard import error_response
from api.trading_accounts import _CHART_BARS, _RUN_ACTIONS, _flag, _optional_query, _whole
from api.trading_api import _body, _not_found, _ok, trading_api_bp
from core.trading import ledger, legacy_import, live_lease
from core.trading.accounts import AccountError
from core.trading.config_schema import risk_increases
from core.trading.lab.metrics import fail
from core.trading.live_orders import AID
from core.trading.market_data import get_market_data
from core.trading.models import money
from core.trading.status import get_live

_PASSWORD_MAX = 200
_PREFLIGHT_SEC = 5         # 토스 앱에서 고치고 바로 다시 누르면 새로 점검해야 합니다. 여러 번 겹쳐 누르는 것만 막습니다
_PASSWORD_ACTIONS = ("start", "resume_buy")

_preflight_lock = threading.Lock()
_preflight_cache: tuple | None = None       # (키, 받은 때, 결과)
_clock = time.monotonic


# ---------------------------------------------------------------- 공통
def _real():
    """실제 계좌의 실행기. 계좌가 없으면 404."""
    hub = get_live()
    hub.store.lock(AID)
    return hub


def _mine():
    """바꾸는 일에 씁니다."""
    hub = _real()
    hub.ensure_mine()
    return hub


def _password_denied(value):
    """통과하면 None, 아니면 거절 응답. 401 은 화면이 로그인으로 보내므로 쓰지 않습니다."""
    if value is None or value == "":
        return error_response(403, "PASSWORD_REQUIRED", "비밀번호를 입력해 주세요.")
    # 글자가 아니거나 너무 긴 값은 해시를 계산하지 않고 틀린 것으로 셉니다(None 을 넘김)
    usable = value if isinstance(value, str) and len(value) <= _PASSWORD_MAX else None
    outcome, retry_after = reauth.verify_admin_password(usable)
    if outcome == "throttled":
        response, status = error_response(429, "TOO_MANY_ATTEMPTS",
                                          f"비밀번호를 여러 번 틀려 잠시 막혔습니다. {retry_after}초 뒤에 다시 해 주세요.",
                                          retry_after=retry_after)
        response.headers["Retry-After"] = str(retry_after)
        return response, status
    if outcome != "ok":
        return error_response(403, "PASSWORD_WRONG", "비밀번호가 맞지 않습니다.")
    return None


def _forget_preflight() -> None:
    global _preflight_cache
    _preflight_cache = None


def _symbol(value) -> str:
    if not isinstance(value, str):
        fail("symbol", "종목 코드를 글자로 적어 주세요.")
    return value


# ---------------------------------------------------------------- 읽기
@trading_api_bp.get("/accounts/real")
def real_detail():
    _optional_query()
    return _ok(_real().snapshot())


@trading_api_bp.get("/accounts/real/ledger")
def real_ledger():
    hub = _real()
    args = _optional_query("before", "limit")
    before = _whole(args["before"], "before", None, 1, 10**12 - 1)
    return _ok(hub.ledger_page(AID, before, _whole(args["limit"], "limit", 50, 1, 200)))


@trading_api_bp.get("/accounts/real/stats")
def real_stats():
    hub = _real()
    _optional_query()
    if not hub.store.read_events(AID):          # 한 번도 켜지 않아 장부가 빈 계좌
        return _ok({**ledger.stats([]), "curve": []})
    return _ok(hub.stats(AID))


@trading_api_bp.get("/accounts/real/bars")
def real_bars():
    hub = _real()
    args = _optional_query("symbol", "bar")
    if not args["symbol"]:
        fail("symbol", "종목을 골라 주세요.")
    if args["bar"] is not None and args["bar"] not in _CHART_BARS:
        fail("bar", f"봉: {', '.join(_CHART_BARS)} 중에서 골라 주세요.")
    try:
        return _ok(hub.chart(AID, args["symbol"], args["bar"]))
    except KeyError:                            # 목록에도 없고 가지고 있지도 않은 종목
        return _not_found()


# ---------------------------------------------------------------- 설정 저장
def _reasons(store, old_raw: dict, old_cfg, new_cfg, new_draft: bool) -> list[str]:
    """비밀번호가 필요한 까닭. 빈 목록이면 필요 없습니다. 무엇이 위험한지는 risk_increases 가 정합니다."""
    if old_cfg is not None:
        return [] if new_draft else risk_increases(old_cfg, new_cfg)
    _cfg, old_draft, errors = store.check(old_raw)
    if old_draft and not errors:
        limits, market = new_cfg.real_limits, new_cfg.market
        return [] if new_draft else ["켤 수 있는 설정으로 처음 저장하기", f"봇에게 맡길 총액 {money(market, limits.budget_total)}",
                                     f"1회 최대 금액 {money(market, limits.max_order_amount)}"]
    return ["저장된 설정에 틀린 값이 있어 무엇이 달라지는지 비교할 수 없습니다"]


@trading_api_bp.post("/accounts/real/config")
def real_config():
    hub = _real()
    data = _body({"config", "rev", "password"}, {"config", "rev"})
    raw, rev = data["config"], data["rev"]
    if not isinstance(rev, int) or isinstance(rev, bool):
        fail("rev", "저장 번호: 소수점 없는 숫자여야 합니다.")
    if not isinstance(raw, dict):
        fail("config", "설정 모양이 올바르지 않습니다.")
    hub.ensure_mine()
    store = hub.store
    with store.lock(AID):
        old_raw = store.raw_config(AID)
        try:
            old_cfg = store.get_config(AID)
        except AccountError as e:
            if e.code != "INVALID":
                raise
            old_cfg = None
    if rev != old_raw.get("rev"):
        raise AccountError("REV_CONFLICT", "다른 창에서 먼저 저장했습니다. 새로 고친 뒤 다시 바꿔 주세요.")
    if raw.get("market", old_raw.get("market")) != old_raw.get("market"):
        fail("market", "시장은 바꿀 수 없습니다.")

    # 틀린 설정은 비밀번호를 묻기 전에 알립니다
    fixed = {key: old_raw.get(key) for key in ("schema", "id", "kind", "market", "created_at", "archived")}
    merged = {**raw, **fixed, "rev": rev + 1}
    new_cfg, new_draft, errors = store.check(merged)
    if errors:
        raise AccountError("INVALID", "설정을 확인해 주세요.", errors)

    reasons = _reasons(store, old_raw, old_cfg, new_cfg, new_draft)
    if reasons:
        password = data.get("password")
        if password is None or password == "":
            return error_response(403, "PASSWORD_REQUIRED", "이렇게 바꾸려면 비밀번호가 필요합니다.",
                                  [{"path": "", "message": text} for text in reasons])
        denied = _password_denied(password)
        if denied:
            return denied
    store.save_config(AID, raw, rev, "web")     # 그사이 다른 창이 저장했으면 rev 가 달라 409
    _forget_preflight()
    hub.wake()
    return _ok(hub.snapshot())


# ---------------------------------------------------------------- 켜기·끄기·팔기
@trading_api_bp.post("/accounts/real/run")
def real_run():
    hub = _real()
    data = _body({"action", "acknowledge", "password"}, {"action"})
    action = data["action"]
    if action not in _RUN_ACTIONS:
        fail("action", f"할 수 있는 일: {', '.join(_RUN_ACTIONS)}")
    acknowledge = _flag(data.get("acknowledge", False), "acknowledge")
    hub.ensure_mine()
    if action in _PASSWORD_ACTIONS:
        denied = _password_denied(data.get("password"))
        if denied:
            return denied
    _forget_preflight()
    if action == "start":
        hub.start_account(AID, acknowledge)
    elif action == "stop":
        hub.stop_account(AID)
    elif action == "sell_all_stop":
        hub.sell_all_stop(AID)
    else:
        hub.pause_buy(AID, action == "pause_buy")
    return _ok({"run": hub.store.run_state(AID).to_dict()})


@trading_api_bp.post("/accounts/real/sell")
def real_sell():
    hub = _real()
    symbol = _symbol(_body({"symbol"}, {"symbol"})["symbol"])
    hub.ensure_mine()
    hub.sell(AID, symbol)
    return _ok({"run": hub.store.run_state(AID).to_dict()})


@trading_api_bp.post("/accounts/real/cash")
@trading_api_bp.post("/accounts/real/reset")
@trading_api_bp.post("/accounts/real/copy")
@trading_api_bp.post("/accounts/real/archive")
@trading_api_bp.post("/accounts/real/delete")
def real_never():
    get_live().store.deposit(AID, None)         # 실제 계좌의 저장소가 '할 수 없는 일'로 거절합니다


# ---------------------------------------------------------------- 만들기·점검
def _legacy():
    """(옮긴 설정 또는 None, 알림)."""
    old = legacy_import.read_legacy()
    if old is None:
        return None, []
    config, notes = legacy_import.build_real_config(old)
    for item in config["symbols"] if config else ():        # 옛 설정에는 종목 코드만 있어 이름을 찾아 넣습니다
        found = get_market_data().search_symbols(config["market"], item["symbol"]) or ()
        item["name"] = next((f["name"] for f in found if f["symbol"] == item["symbol"]), item["name"])
    return config, notes


@trading_api_bp.get("/real/import")
def real_import():
    _optional_query()
    config, notes = _legacy()
    return _ok({"exists": get_live().store.exists(), "available": config is not None,
                "market": config["market"] if config else None, "config": config, "notes": notes})


@trading_api_bp.post("/real/create")
def real_create():
    data = _body({"market", "from_legacy"}, {"market", "from_legacy"})
    market = data["market"]
    if market not in ("US", "KR"):
        fail("market", "시장은 미국(US) 또는 국내(KR)만 고를 수 있습니다.")
    from_legacy = _flag(data["from_legacy"], "from_legacy")
    hub = get_live()
    hub.ensure_mine()
    config = None
    if from_legacy:
        config, notes = _legacy()
        if config is None:
            fail("from_legacy", notes[0] if notes else "옮길 예전 실거래 설정이 없습니다.")
        if config["market"] != market:
            fail("market", "예전 설정의 시장과 다릅니다.")
    hub.store.create(market, config)
    _forget_preflight()
    return _ok(hub.snapshot(), 201)


@trading_api_bp.get("/real/preflight")
def real_preflight():
    global _preflight_cache
    _optional_query()
    hub = _real()
    if hub.store.run_state(AID).running:
        raise AccountError("RUNNING", "실거래가 켜져 있습니다. 점검은 끈 상태에서 합니다.")
    with _preflight_lock:
        # 설정이나 토스 키가 바뀌었거나 예전 봇을 끈 경우에는 다시 점검합니다
        key = (id(hub), hub.store.meta(AID).rev, live_lease.check("new"), hub.client.mark)
        cached = _preflight_cache
        if cached is not None and cached[0] == key and _clock() - cached[1] < _PREFLIGHT_SEC:
            return _ok(cached[2])
        items = hub.preflight()
        out = {"items": items, "blocked": any(i["level"] == "block" for i in items), "checked_at": int(time.time())}
        _preflight_cache = (key, _clock(), out)
    return _ok(out)


# ---------------------------------------------------------------- 사용자가 확인하는 일
def _confirmed(data: dict, work):
    """비밀번호를 확인한 뒤 한 가지 일을 하고 새 상태를 돌려줍니다."""
    hub = _mine()
    denied = _password_denied(data.get("password"))
    if denied:
        return denied
    work(hub)
    _forget_preflight()
    return _ok(hub.snapshot())


@trading_api_bp.post("/real/orders/<local_id>/resolve")
def real_resolve(local_id):
    _real()
    data = _body({"is_bot_order", "order_id", "password"}, {"is_bot_order"})
    is_bot_order = _flag(data["is_bot_order"], "is_bot_order")
    order_id = data.get("order_id")
    if order_id is not None and not isinstance(order_id, str):
        fail("order_id", "주문 번호를 글자로 적어 주세요.")
    return _confirmed(data, lambda hub: hub.resolve(local_id, is_bot_order, order_id))


@trading_api_bp.post("/real/orders/<local_id>/settle")
def real_settle(local_id):
    _real()
    data = _body({"password"})
    return _confirmed(data, lambda hub: hub.settle(local_id))


@trading_api_bp.post("/real/match")
def real_match():
    _real()
    data = _body({"symbol", "password"}, {"symbol"})
    symbol = _symbol(data["symbol"])
    return _confirmed(data, lambda hub: hub.match_holdings(symbol))


@trading_api_bp.post("/real/take-over")
def real_take_over():
    _real()
    data = _body({"symbol", "password"}, {"symbol"})
    symbol = _symbol(data["symbol"])
    return _confirmed(data, lambda hub: hub.take_over(symbol))
