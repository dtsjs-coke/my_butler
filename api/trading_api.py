"""새 주식 기능의 API `/vwap/api/trading` (설계 12.2·12.3장). 공통 부분, 목록·검색, 백테스트(/lab/*)가 여기에 있고,
가상 계좌 경로는 같은 블루프린트를 쓰는 api/trading_accounts.py 에 있습니다.

- 모든 경로는 관리자 세션 쿠키만 받습니다. 블루프린트 before_request 에서 한 번에 확인하므로 경로를 추가해도 빠지지 않습니다.
- 상태를 바꾸는 요청은 같은 곳에서 출처·형식·크기를 확인합니다(api/origin_guard.py).
- 응답: {"ok":true,"data":…} 또는 {"ok":false,"error":{"code","message","fields":[{"path","message"}]}}
- 저장하는 결과는 서버가 직접 계산해 기억한 것만입니다. 화면이 보낸 숫자는 받지 않습니다.
"""
import json
import logging
import math
import secrets
import threading
import time
from collections import OrderedDict
from datetime import date, timedelta

from flask import Blueprint, g, jsonify, request
from werkzeug.exceptions import HTTPException

from api import auth as butler_auth
from api import origin_guard
from api.origin_guard import error_response
from core.trading import config_schema, models
from core.trading.filters import FILTERS
from core.trading.guards import GUARDS
from core.trading.lab import dca, job, results, swing
from core.trading.lab.metrics import DIVIDEND_TAX_PCT, Checker, LabError, day_text, fail
from core.trading.market_data import HistoryError, get_market_data
from core.trading.methods.registry import METHODS, PRESETS

logger = logging.getLogger("vwap_bot")

trading_api_bp = Blueprint("trading_api", __name__, url_prefix="/vwap/api/trading")

RECENT_LIMIT = 20
RECENT_SEC = 3600
MAX_PREVIEW_BARS = 5_000
MAX_5M_WEEKDAYS = 70            # 60거래일 + 휴장일 여유. 이보다 길면 내려받기 전에 거절
_FIRST_DATE = date(1970, 1, 2)
_NOTICE = "지금까지 시험한 어떤 기법도 비용을 뺀 뒤 꾸준히 버는 것이 확인되지 않았습니다."
_FEE_NOTE = "수수료·세금은 내 계좌와 다를 수 있으니 직접 확인해 주세요."

_calc_lock = threading.Lock()
_recent_lock = threading.Lock()
_recent: "OrderedDict[str, tuple[float, str, dict, dict]]" = OrderedDict()   # 번호 → (시각, 종류, 입력, 결과)
_clock = time.monotonic


# ---------------------------------------------------------------- 공통
@trading_api_bp.before_request
def _guard():
    if not butler_auth.has_admin_session():
        return error_response(401, "LOGIN_REQUIRED", "로그인이 필요합니다.")
    return origin_guard.check_request()


@trading_api_bp.errorhandler(LabError)
def _on_lab_error(error):
    return error_response(422, "INVALID", "입력을 확인해 주세요.",
                          [{"path": e.path, "message": e.message} for e in error.errors])


@trading_api_bp.errorhandler(HistoryError)
def _on_history_error(error):
    return error_response(503, "DATA_UNAVAILABLE", str(error),
                          [{"path": "symbol", "message": str(error)}], symbol=error.symbol)


@trading_api_bp.errorhandler(Exception)
def _on_unexpected(error):
    if isinstance(error, HTTPException):
        return error
    logger.error(f"[주식 API] {request.endpoint} 처리 실패 ({type(error).__name__})", exc_info=True)
    return error_response(500, "SERVER_ERROR", "처리 중 문제가 생겼습니다. 잠시 뒤 다시 해 주세요.")


def _ok(data, status=200):
    return jsonify({"ok": True, "data": data}), status


def _not_found():
    return error_response(404, "NOT_FOUND", "찾을 수 없습니다.")


def _reject_constant(name):
    raise ValueError(name)


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite")
    return value


def _small_int(text):
    if len(text) > 18:
        raise ValueError("too large")
    return int(text)


def _body(keys: set, required: set = frozenset()) -> dict:
    """본문 JSON 객체. 모르는 칸과 빠진 칸은 거부합니다. 빈 본문은 {} 로 봅니다."""
    raw = g.request_body
    try:
        data = json.loads(raw, parse_constant=_reject_constant, parse_float=_finite_float,
                          parse_int=_small_int) if raw else {}
    except (ValueError, RecursionError):
        fail("body", "보낸 내용을 읽을 수 없습니다. 아주 큰 숫자나 NaN 은 쓸 수 없습니다.")
    if not isinstance(data, dict):
        fail("body", "보낸 내용의 모양이 올바르지 않습니다.")
    _only(data, keys, required, "")
    return data


def _only(data: dict, keys: set, required: set, prefix: str) -> None:
    check = Checker()
    for key in data:
        if key not in keys:
            check.add(f"{prefix}{key}"[:60], "알 수 없는 항목입니다.")
    for key in sorted(required - set(data)):
        check.add(f"{prefix}{key}", "빠진 항목입니다.")
    check.done()


def _query(*names: str) -> dict:
    check = Checker()
    for key in request.args:
        if key not in names:
            check.add(key[:60], "알 수 없는 항목입니다.")
    for key in names:
        if len(request.args.getlist(key)) != 1:
            check.add(key, "한 번만 적어 주세요.")
    check.done()
    return {key: request.args[key] for key in names}


def _check_dates(data: dict) -> None:
    """너무 옛날이거나 먼 앞날의 날짜는 시세를 받기 전에 거절합니다. 모양 검사는 계산 함수가 합니다."""
    check = Checker()
    last = date.today() + timedelta(days=1)
    for key, name in (("start", "시작일"), ("end", "마지막 날")):
        day = check.day(data.get(key), key, name)
        if day is not None and not _FIRST_DATE <= day <= last:
            check.add(key, f"{name}: {_FIRST_DATE.isoformat()}부터 오늘까지의 날짜를 골라 주세요.")
    check.done()


# ---------------------------------------------------------------- 안내 문장과 최근 결과
def _merge_notes(own: list, refs: list) -> list:
    """계산 함수의 안내 + 시세 파일의 안내. 같은 문장은 한 번만, 종목이 여럿이면 어느 종목인지 붙입니다."""
    out = list(dict.fromkeys(own))
    owners: dict[str, list] = {}
    for symbol, notes in refs:
        for note in notes:
            owners.setdefault(note, []).append(symbol)
    for note, symbols in owners.items():
        if len(refs) > 1 and not note.startswith(symbols[0]):
            note = f"{note} ({', '.join(symbols)})"
        if note not in out:
            out.append(note)
    return out


def _remember(source: str, kind: str, input_: dict, output: dict) -> None:
    with _recent_lock:
        _recent[source] = (_clock(), kind, input_, output)
        while len(_recent) > RECENT_LIMIT:
            _recent.popitem(last=False)


def _recall(source: str):
    """(종류, 입력, 결과) 또는 None."""
    with _recent_lock:
        now = _clock()
        for key in [k for k, v in _recent.items() if now - v[0] > RECENT_SEC]:
            del _recent[key]
        found = _recent.get(source)
    return None if found is None else found[1:]


def _calculate(kind: str, data: dict, work):
    """계산은 종류를 합쳐 한 번에 하나."""
    if not _calc_lock.acquire(blocking=False):
        return error_response(429, "BUSY", "다른 계산을 하는 중입니다. 끝난 뒤 다시 눌러 주세요.")
    try:
        output = work()
    finally:
        _calc_lock.release()
    source = "c_" + secrets.token_hex(6)
    _remember(source, kind, data, output)
    return _ok({**output, "source": source})


# ---------------------------------------------------------------- 시세
def _bars_and_notes(market, name: str, symbol: str, bar: str, start: str, end: str):
    ref = market.history(name, symbol, bar, start, end)
    return ref.bars(), list(ref.notes)


def _dividends(market, name: str, symbol: str, start: str, end: str):
    """배당을 받지 못하면 None (없는 것은 빈 목록)."""
    try:
        return market.dividends(name, symbol, start, end)
    except HistoryError:
        return None


# ---------------------------------------------------------------- 목록·검색
def _params(specs) -> list:
    return [{"key": p.key, "label": p.label, "kind": p.kind,
             "default": {m: p.default_for(m) for m in models.MARKETS},
             "min": p.min, "max": p.max, "step": p.step, "unit": p.unit, "help": p.help,
             "choices": {m: [{"value": v, "label": label} for v, label in p.choices_for(m)] for m in models.MARKETS}
             if p.kind == "choice" else None}
            for p in specs]


def _catalog() -> dict:
    methods = []
    for method in METHODS.values():
        s = method.spec
        methods.append({
            "id": s.id, "name": s.name, "family": s.family, "timeframe": s.timeframe,
            "holds_overnight": s.holds_overnight, "once_per_day": s.once_per_day,
            "skip_filters": list(s.skip_filters), "summary": s.summary, "how_buy": s.how_buy,
            "how_sell": s.how_sell, "good_when": s.good_when, "bad_when": s.bad_when, "params": _params(s.params)})
    return {
        "notice": _NOTICE, "fee_note": _FEE_NOTE,
        "methods": methods,
        "filters": [{"id": f.spec.id, "name": f.spec.name, "summary": f.spec.summary, "default_on": f.spec.default_on,
                     "params": _params(f.spec.params)} for f in FILTERS.values()],
        "guards": [{"id": x.id, "name": x.name, "summary": x.summary, "default_on": x.default_on,
                    "params": _params(x.params)} for x in GUARDS.values()],
        "presets": [{"id": p.id, "name": p.name, "text": p.text, "methods": list(p.methods)} for p in PRESETS],
        "limits": _params(config_schema.LIMIT_SPECS),
        "cost": _params(config_schema.COST_SPECS),
        "bars": [{"value": key, "label": f"{sec // 60}분"} for key, sec in models.BAR_SECONDS.items()],
        "max_symbols": config_schema.MAX_SYMBOLS,
        "name_max": 30,
        "defaults": {m: config_schema.default_config("paper", m) for m in models.MARKETS},
        "lab": {
            "cash": {m: {"min": low, "max": high} for m, (low, high) in job.CASH.items()},
            "dividend_tax_pct": DIVIDEND_TAX_PCT,
            "dca": {"max_items": dca.MAX_ITEMS, "max_years": dca.MAX_YEARS, "max_buys": dca.MAX_BUYS},
            "swing": {"max_years": swing.MAX_YEARS, "max_5m_days": swing.MAX_5M_DAYS, "max_grid": swing.MAX_GRID,
                      "max_actions": swing.MAX_ACTIONS},
            "method": {"max_bars": job.MAX_BARS, "max_years": job.MAX_YEARS},
            "results": {"max": results.MAX_RESULTS, "name_max": results.MAX_NAME},
        },
    }


@trading_api_bp.get("/catalog")
def catalog():
    _query()
    return _ok(_catalog())


@trading_api_bp.get("/symbols")
def symbols():
    args = _query("market", "q")
    check = Checker()
    check.choice(args["market"], "market", "시장", models.MARKETS)
    query = args["q"].strip()
    if not 1 <= len(query) <= 20:
        check.add("q", "검색어: 1~20자로 적어 주세요.")
    check.done()
    found = get_market_data().search_symbols(args["market"], query)
    if found is None:
        return error_response(503, "DATA_UNAVAILABLE", "종목 목록을 받지 못했습니다. 종목 코드를 직접 적어 주세요.")
    return _ok(found)


# ---------------------------------------------------------------- 정기 매수
_DCA_KEYS = {"items", "start", "end", "currency", "amount", "schedule", "weekday", "monthday", "fractional",
             "reinvest_dividends", "fee_buy_pct", "fee_sell_pct", "fx_fee_pct", "dividend_tax_pct"}


def _dca_plan(data: dict) -> dca.DcaPlan:
    items = data["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= dca.MAX_ITEMS:
        fail("items", f"종목: 1~{dca.MAX_ITEMS}개를 골라 주세요.")
    rows = []
    for n, item in enumerate(items):
        if not isinstance(item, dict):
            fail(f"items.{n}", f"{n + 1}번째 종목: 시장, 종목, 비율을 모두 적어 주세요.")
        _only(item, {"market", "symbol", "weight"}, {"market", "symbol", "weight"}, f"items.{n}.")
        rows.append((item["market"], item["symbol"], item["weight"]))
    values = {"fee_buy_pct": None, "fee_sell_pct": None, **{k: v for k, v in data.items() if k != "items"}}
    plan = dca.DcaPlan(items=tuple(rows), **values)
    dca.check_plan(plan)
    return plan


@trading_api_bp.post("/lab/dca")
def lab_dca():
    data = _body(_DCA_KEYS, {"items", "start", "end", "currency", "amount", "schedule"})
    _check_dates(data)
    plan = _dca_plan(data)

    def work():
        market = get_market_data()
        prices, payouts, refs = {}, {}, []
        for name, symbol, _weight in plan.items:
            prices[symbol], notes = _bars_and_notes(market, name, symbol, "1d", plan.start, plan.end)
            payouts[symbol] = _dividends(market, name, symbol, plan.start, plan.end)
            refs.append((symbol, notes))
        rates = {}
        if plan.currency == "KRW" and any(name == "US" for name, _s, _w in plan.items):
            rates = market.fx_daily(plan.start, plan.end)
        output = dca.run_dca(plan, prices, rates, payouts)
        output["notes"] = _merge_notes(output["notes"], refs)
        return output

    return _calculate("dca", data, work)


# ---------------------------------------------------------------- 사팔사팔·간격표·직접 찍기
_COMMON_KEYS = {"market", "symbol", "start", "end", "bar", "fractional", "cost", "reinvest_dividends",
                "dividend_tax_pct"}
_SWING_KEYS = _COMMON_KEYS | {"entry_price", "amount", "qty", "sell_up_pct", "sell_ratio_pct", "buy_down_pct",
                              "runaway", "runaway_value", "stop_loss_pct", "after_stop"}
_GRID_KEYS = _SWING_KEYS | {"ups", "downs"}
_MANUAL_KEYS = _COMMON_KEYS | {"actions", "amount"}
_REQUIRED = {"market", "symbol", "start", "end"}
_COST_KEYS = {p.key for p in config_schema.COST_SPECS}


def _cost(data: dict) -> models.Cost:
    """적지 않은 칸은 그 시장의 기본 비용입니다(비용은 항상 뺍니다)."""
    given = data.get("cost", {})
    if not isinstance(given, dict):
        fail("cost", "비용: 설정 모양이 올바르지 않습니다.")
    _only(given, _COST_KEYS, set(), "cost.")
    market = data.get("market")
    market = market if market in models.MARKETS else "US"
    return models.Cost(**{p.key: given.get(p.key, p.default_for(market)) for p in config_schema.COST_SPECS})


def _swing_values(data: dict) -> dict:
    values = {k: v for k, v in data.items() if k not in ("cost", "ups", "downs", "actions")}
    values["cost"] = _cost(data)
    value = values.get("runaway_value", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        fail("runaway_value", "기다릴 날·따라 살 폭: 숫자로 적어 주세요.")
    return values


def _one_symbol(plan, run):
    """한 종목 계산: 시세와 배당을 받아 run(bars, dividends) 를 부릅니다."""
    if plan.bar == "5m":
        first, last = date.fromisoformat(plan.start), date.fromisoformat(plan.end)
        weekdays = sum(1 for n in range(min((last - first).days + 1, 366))
                       if (first + timedelta(days=n)).weekday() < 5)
        if weekdays > MAX_5M_WEEKDAYS:
            fail("start", f"5분봉은 {swing.MAX_5M_DAYS}거래일까지만 계산합니다. 시작일을 늦춰 주세요.")
    market = get_market_data()
    bars, notes = _bars_and_notes(market, plan.market, plan.symbol, plan.bar, plan.start, plan.end)
    output = run(bars, _dividends(market, plan.market, plan.symbol, plan.start, plan.end))
    output["notes"] = _merge_notes(output["notes"], [(plan.symbol, notes)])
    return output


@trading_api_bp.post("/lab/swing")
def lab_swing():
    data = _body(_SWING_KEYS, _REQUIRED)
    _check_dates(data)
    plan = swing.SwingPlan(**_swing_values(data))
    swing.check_plan(plan)
    return _calculate("swing", data, lambda: _one_symbol(plan, lambda b, d: swing.run_swing(plan, b, d)))


@trading_api_bp.post("/lab/swing/grid")
def lab_grid():
    data = _body(_GRID_KEYS, _REQUIRED | {"ups", "downs"})
    _check_dates(data)
    ups, downs = data["ups"], data["downs"]
    check = Checker()
    for key, values, high in (("ups", ups, 100), ("downs", downs, 50)):
        if not isinstance(values, list) or not 1 <= len(values) <= swing.MAX_GRID:
            check.add(key, f"1~{swing.MAX_GRID}개를 골라 주세요.")
            continue
        for n, value in enumerate(values):
            check.number(value, f"{key}.{n}", "폭", 0.5, high)
    check.done()
    plan = swing.SwingPlan(**{**_swing_values(data), "sell_up_pct": ups[0], "buy_down_pct": downs[0]})
    swing.check_plan(plan)
    return _calculate("grid", data, lambda: _one_symbol(plan, lambda b, d: swing.run_grid(plan, b, d, ups, downs)))


@trading_api_bp.post("/lab/manual")
def lab_manual():
    data = _body(_MANUAL_KEYS, _REQUIRED | {"actions", "amount"})
    _check_dates(data)
    values = {k: v for k, v in data.items() if k not in ("cost", "actions")}
    actions = data["actions"]
    plan = swing.ManualPlan(actions=tuple(actions) if isinstance(actions, list) else actions,
                            cost=_cost(data), **values)
    swing.check_manual(plan)
    return _calculate("manual", data, lambda: _one_symbol(plan, lambda b, d: swing.run_manual(plan, b, d)))


# ---------------------------------------------------------------- 조건 정하기 전에 보는 일봉
@trading_api_bp.get("/lab/bars")
def lab_bars():
    args = _query("market", "symbol", "start", "end")
    check = Checker()
    if check.choice(args["market"], "market", "시장", models.MARKETS):
        if not config_schema.SYMBOL_RE[args["market"]].fullmatch(args["symbol"]):
            check.add("symbol", "종목: 종목 코드의 형식이 올바르지 않습니다.")
    check.period(args["start"], args["end"], swing.MAX_YEARS + 10)
    check.done()
    _check_dates(args)
    bars, notes = _bars_and_notes(get_market_data(), args["market"], args["symbol"], "1d", args["start"], args["end"])
    rows = [[day_text(day), o, h, low, c, v] for day, o, h, low, c, v in
            zip(bars.day.tolist(), bars.o.tolist(), bars.h.tolist(), bars.l.tolist(), bars.c.tolist(), bars.v.tolist())]
    truncated = len(rows) > MAX_PREVIEW_BARS
    if truncated:
        notes.append(f"봉이 많아 최근 {MAX_PREVIEW_BARS:,}개만 보여 줍니다.")
    return _ok({"bars": rows[-MAX_PREVIEW_BARS:], "notes": list(dict.fromkeys(notes)), "truncated": truncated})


# ---------------------------------------------------------------- 기법 시험
def _shown_job(status: dict) -> dict:
    """실패 문구에 붙는 내부 이름은 응답에 넣지 않습니다."""
    message = status.get("message")
    if status.get("state") == "failed" and isinstance(message, str) and message.startswith(job.BROKEN_TEXT):
        status = {**status, "message": job.BROKEN_TEXT + ". 잠시 뒤 다시 해 주세요."}
    return status


@trading_api_bp.post("/lab/method")
def lab_method():
    data = _body({"config", "cash", "start", "end"}, {"config", "cash", "start", "end"})
    _check_dates(data)
    config = data["config"]
    if not isinstance(config, dict):
        fail("config", "설정 모양이 올바르지 않습니다.")
    if config.get("kind") != "paper":
        fail("config.kind", "기법 시험은 가상(paper) 설정으로만 합니다.")
    name = config.get("name")
    if name is None or (isinstance(name, str) and not name.strip()):
        name = "기법 시험"
    config = {**config, "id": "p_" + secrets.token_hex(4), "name": name}
    try:
        job_id = job.get_job_manager().start(config, data["cash"], data["start"], data["end"])
    except job.Busy as e:
        return error_response(409, "BUSY", str(e), job_id=e.job_id)
    return _ok({"job_id": job_id}, 202)


@trading_api_bp.get("/lab/jobs/<job_id>")
def lab_job(job_id):
    status = job.get_job_manager().status(job_id)
    if status is None:
        return _not_found()
    return _ok(_shown_job(status))


@trading_api_bp.post("/lab/jobs/<job_id>/cancel")
def lab_job_cancel(job_id):
    _body(set())
    if not job.JOB_RE.fullmatch(job_id) or not job.get_job_manager().cancel(job_id):
        return _not_found()
    return _ok({"job_id": job_id})


# ---------------------------------------------------------------- 저장한 결과
_RESULT_STATUS = {"NOT_FOUND": 404, "LIMIT_REACHED": 409, "INVALID": 422}


def _result_error(e: results.ResultError, message: str | None = None):
    if e.code == "NOT_FOUND":
        return _not_found()
    return error_response(_RESULT_STATUS[e.code], e.code, message or str(e))


_BROKEN_FILE = "저장한 결과 파일이 깨져 읽을 수 없습니다."


def _result_name(value: object) -> str:
    try:
        return results.check_name(value)
    except results.ResultError as e:
        fail("name", str(e))


def _finished(source: object):
    """(종류, 입력, 결과) 또는 None. source 는 최근 계산 번호나 끝난 기법 시험의 작업 번호."""
    if not isinstance(source, str):
        return None
    if job.JOB_RE.fullmatch(source):
        status = job.get_job_manager().status(source)
        if status is None or status.get("state") != "done":
            return None
        return "method", status["input"], status["result"]
    return _recall(source)


@trading_api_bp.get("/lab/results")
def lab_results():
    _query()
    return _ok(results.list_results())


@trading_api_bp.post("/lab/results")
def lab_results_save():
    data = _body({"kind", "name", "source"}, {"kind", "name", "source"})
    name = _result_name(data["name"])
    found = _finished(data["source"])
    if found is None:
        return error_response(404, "NOT_FOUND", "계산 결과가 오래되어 없습니다. 다시 계산한 뒤 저장해 주세요.")
    kind, input_, output = found
    if data["kind"] != kind:
        fail("kind", "계산한 종류와 저장하려는 종류가 다릅니다.")
    try:
        rid = results.save(kind, name, input_, output)
    except results.ResultError as e:
        return _result_error(e)
    return _ok({"id": rid}, 201)


@trading_api_bp.get("/lab/results/<rid>")
def lab_result(rid):
    try:
        return _ok(results.get(rid))
    except results.ResultError as e:
        return _result_error(e, _BROKEN_FILE)


@trading_api_bp.post("/lab/results/<rid>/rename")
def lab_result_rename(rid):
    name = _result_name(_body({"name"}, {"name"})["name"])
    try:
        results.rename(rid, name)
    except results.ResultError as e:
        return _result_error(e, _BROKEN_FILE)
    return _ok({"id": rid, "name": name})


@trading_api_bp.post("/lab/results/<rid>/delete")
def lab_result_delete(rid):
    _body(set())
    try:
        results.delete(rid)
    except results.ResultError as e:
        return _result_error(e, _BROKEN_FILE)
    return _ok({"id": rid})


# ---------------------------------------------------------------- 계좌
from api import trading_accounts  # noqa: E402,F401  같은 블루프린트에 계좌 경로를 붙입니다(위의 확인이 그대로 걸림)
from api import trading_real  # noqa: E402,F401  실거래 경로도 같은 블루프린트에 붙입니다
