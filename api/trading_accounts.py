"""가상 계좌 API: 현황, 계좌, 사건, 옛 거래 기록 (설계 12.3장). `api/trading_api.py` 의 블루프린트에 붙입니다.

- 관리자 세션·출처·형식·크기 확인은 블루프린트의 before_request 가 합니다. 여기서 따로 만들지 않습니다.
- 계좌를 바꾸는 일은 AccountStore·PaperHub 의 함수로만 합니다. 여기서 계좌 파일을 읽고 쓰지 않습니다.
- 실거래 계좌(real)의 경로는 api/trading_real.py 에 있습니다. 여기의 /accounts/<aid> 경로는 가상 계좌 번호가 아니면 404 입니다.
  /overview 와 /events 만 실제 계좌(만든 뒤에만)를 함께 다룹니다.
- 오류 문장은 AccountError 의 것을 그대로 씁니다. 파일 이름과 예외 이름은 저장소와 실행기가 로그에만 남깁니다.
"""
import logging
import math
import re
from dataclasses import asdict

from flask import request

from api.origin_guard import error_response
from api.trading_api import _body, _not_found, _ok, trading_api_bp
from core.trading.accounts import AccountError
from core.trading.lab.metrics import Checker, fail
from core.trading.live_orders import AID
from core.trading.models import BAR_SECONDS
from core.trading.status import get_hub, get_live, get_store
from core.vwap.config_manager import VwapConfigManager

logger = logging.getLogger("vwap_bot")

_STATUS = {"NOT_FOUND": 404, "INVALID": 422, "LIMIT_REACHED": 409, "RUNNING": 409, "STOPPED": 409, "AUTO_STOPPED": 409,
           "REV_CONFLICT": 409, "BUSY": 409, "CORRUPT": 409, "SAVE_FAILED": 500,
           "PREFLIGHT_BLOCKED": 409, "LEGACY_RUNNING": 409, "RESOLVED": 409}
_RUN_ACTIONS = ("start", "stop", "pause_buy", "resume_buy", "sell_all_stop")
_CHART_BARS = (*BAR_SECONDS, "1d")
_LEGACY_MODES = ("real", "virtual_1", "virtual_2", "virtual_3")
_LEGACY_KEYS = ("timestamp", "ticker", "side", "price", "qty", "pnl", "roi", "reason_code", "holding_minutes",
                "slippage", "slippage_pct", "fill_source")


# ---------------------------------------------------------------- 공통
@trading_api_bp.errorhandler(AccountError)
def _on_account_error(error):
    if error.code not in _STATUS:
        logger.error(f"[주식 API] 모르는 계좌 오류 코드: {error.code}")
    return error_response(_STATUS.get(error.code, 500), error.code, str(error),
                          [{"path": f.path, "message": f.message} for f in error.fields])


def _need_account(aid: str) -> None:
    """번호의 모양이 틀렸거나 없는 계좌면 본문을 보기 전에 404."""
    get_store().lock(aid)


def _optional_query(*names: str) -> dict:
    """모두 없어도 되는 조회 칸. 모르는 칸과 두 번 적은 칸은 거절합니다."""
    check = Checker()
    for key in request.args:
        if key not in names:
            check.add(key[:60], "알 수 없는 항목입니다.")
        elif len(request.args.getlist(key)) != 1:
            check.add(key, "한 번만 적어 주세요.")
    check.done()
    return {key: request.args.get(key) for key in names}


def _whole(text, key: str, default, low: int, high: int):
    if text is None:
        return default
    if not re.fullmatch(r"[0-9]{1,12}", text) or not low <= int(text) <= high:
        fail(key, f"{low:,}~{high:,} 사이의 숫자여야 합니다.")
    return int(text)


def _flag(value, key: str) -> bool:
    if not isinstance(value, bool):
        fail(key, "참(true) 또는 거짓(false)만 쓸 수 있습니다.")
    return value


def _run_of(aid: str) -> dict:
    return {"run": get_store().run_state(aid).to_dict()}


# ---------------------------------------------------------------- 현황·만들기
@trading_api_bp.get("/overview")
def overview():
    """화면이 5초마다 부릅니다. 메모리의 값만 읽습니다."""
    _optional_query()
    rows, live = get_hub().overview(), get_live()
    if live.store.exists():                     # 실제 계좌는 만든 뒤에만 보입니다. 줄의 kind 는 "real"
        live.check_thread()
        rows += live.overview()
    return _ok(rows)


@trading_api_bp.post("/accounts")
def account_create():
    data = _body({"config", "cash"}, {"config", "cash"})
    return _ok(asdict(get_store().create(data["config"], data["cash"])), 201)


# ---------------------------------------------------------------- 계좌 읽기
@trading_api_bp.get("/accounts/<aid>")
def account_detail(aid):
    _need_account(aid)
    _optional_query()
    return _ok(get_hub().snapshot(aid))


@trading_api_bp.get("/accounts/<aid>/ledger")
def account_ledger(aid):
    _need_account(aid)
    args = _optional_query("before", "limit")
    before = _whole(args["before"], "before", None, 1, 10**12 - 1)
    return _ok(get_hub().ledger_page(aid, before, _whole(args["limit"], "limit", 50, 1, 200)))


@trading_api_bp.get("/accounts/<aid>/stats")
def account_stats(aid):
    _need_account(aid)
    _optional_query()
    return _ok(get_hub().stats(aid))


@trading_api_bp.get("/accounts/<aid>/bars")
def account_bars(aid):
    _need_account(aid)
    args = _optional_query("symbol", "bar")
    if not args["symbol"]:
        fail("symbol", "종목을 골라 주세요.")
    if args["bar"] is not None and args["bar"] not in _CHART_BARS:
        fail("bar", f"봉: {', '.join(_CHART_BARS)} 중에서 골라 주세요.")
    try:
        return _ok(get_hub().chart(aid, args["symbol"], args["bar"]))
    except KeyError:                                    # 목록에도 없고 가지고 있지도 않은 종목
        return _not_found()


# ---------------------------------------------------------------- 계좌 바꾸기
@trading_api_bp.post("/accounts/<aid>/config")
def account_config(aid):
    _need_account(aid)
    data = _body({"config", "rev"}, {"config", "rev"})
    rev = data["rev"]
    if not isinstance(rev, int) or isinstance(rev, bool):
        fail("rev", "저장 번호: 소수점 없는 숫자여야 합니다.")
    cfg = get_store().save_config(aid, data["config"], rev, "web")
    return _ok({"rev": cfg.rev, "config": cfg.to_dict()})


@trading_api_bp.post("/accounts/<aid>/cash")
def account_cash(aid):
    _need_account(aid)
    data = _body({"op", "amount"}, {"op", "amount"})
    if data["op"] not in ("deposit", "withdraw"):
        fail("op", "넣기(deposit) 또는 빼기(withdraw)만 할 수 있습니다.")
    store = get_store()
    move = store.deposit if data["op"] == "deposit" else store.withdraw
    return _ok(move(aid, data["amount"]))


@trading_api_bp.post("/accounts/<aid>/run")
def account_run(aid):
    """켜기와 끄기는 반드시 실행기(hub)의 함수로 합니다. 저장소의 start 는 스레드를 켜지 않습니다."""
    _need_account(aid)
    data = _body({"action", "acknowledge"}, {"action"})
    action = data["action"]
    if action not in _RUN_ACTIONS:
        fail("action", f"할 수 있는 일: {', '.join(_RUN_ACTIONS)}")
    acknowledge = _flag(data.get("acknowledge", False), "acknowledge")
    hub = get_hub()
    if action == "start":
        hub.start_account(aid, acknowledge)
    elif action == "stop":
        hub.stop_account(aid)
    elif action == "sell_all_stop":
        hub.sell_all_stop(aid)
    else:
        hub.pause_buy(aid, action == "pause_buy")
    return _ok(_run_of(aid))


@trading_api_bp.post("/accounts/<aid>/sell")
def account_sell(aid):
    _need_account(aid)
    symbol = _body({"symbol"}, {"symbol"})["symbol"]
    if not isinstance(symbol, str):
        fail("symbol", "종목 코드를 글자로 적어 주세요.")
    get_hub().sell(aid, symbol)
    return _ok(_run_of(aid))


@trading_api_bp.post("/accounts/<aid>/reset")
def account_reset(aid):
    _need_account(aid)
    data = _body({"cash"}, {"cash"})
    return _ok(asdict(get_store().reset(aid, data["cash"])))


@trading_api_bp.post("/accounts/<aid>/copy")
def account_copy(aid):
    _need_account(aid)
    data = _body({"name"}, {"name"})
    return _ok(asdict(get_store().copy(aid, data["name"])), 201)


@trading_api_bp.post("/accounts/<aid>/archive")
def account_archive(aid):
    _need_account(aid)
    on = _flag(_body({"archived"}, {"archived"})["archived"], "archived")
    return _ok(asdict(get_store().archive(aid, on)))


@trading_api_bp.post("/accounts/<aid>/delete")
def account_delete(aid):
    _need_account(aid)
    data = _body({"confirm_name"}, {"confirm_name"})
    get_store().delete(aid, data["confirm_name"])
    return _ok({"id": aid})


# ---------------------------------------------------------------- 사건·옛 거래 기록
@trading_api_bp.get("/events")
def events():
    args = _optional_query("limit", "account")
    limit = _whole(args["limit"], "limit", 50, 1, 200)
    if args["account"] == AID:
        get_live().store.lock(AID)              # 만들지 않았으면 404
    elif args["account"] is not None:
        _need_account(args["account"])
    return _ok(get_hub().events.read(limit, args["account"]))


def _plain_value(value):
    """화면에 줄 수 있는 값(글자, 유한한 숫자, 참·거짓)만. 묶음이나 NaN 은 비웁니다."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value if isinstance(value, (str, int)) else None


@trading_api_bp.get("/legacy/trades")
def legacy_trades():
    """옛 봇의 거래 기록(읽기 전용, 최신순). 화면에 쓰는 칸만 줍니다."""
    args = _optional_query("mode", "limit")
    if args["mode"] not in _LEGACY_MODES:
        fail("mode", f"{', '.join(_LEGACY_MODES)} 중에서 골라 주세요.")
    limit = _whole(args["limit"], "limit", 50, 1, 200)
    saved = VwapConfigManager.load_trades(args["mode"].upper())
    rows = [row for row in (saved if isinstance(saved, list) else []) if isinstance(row, dict)]
    return _ok([{key: _plain_value(row.get(key)) for key in _LEGACY_KEYS} for row in rows[::-1][:limit]])
