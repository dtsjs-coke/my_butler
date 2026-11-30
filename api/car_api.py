"""
내 차 관리(/car) Flask Blueprint — 라우트만 두고 로직은 core.car_manager 에 위임한다.

설계 문서: docs/car_manager_design.md 4장·10-8장(예약)   관련 ADR: ADR-0013, ADR-0011, ADR-0014

- 페이지 /car 는 page_login_required, 모든 /api/cars*·/api/car_records*·/api/car_plans* 는 vwap_api.admin_required(세션 전용).
  API 토큰(X-Butler-Token)으로는 접근할 수 없다.
- 본문은 Content-Type: application/json 의 JSON 객체만 받는다(16KB 상한).
- 차량 삭제는 비밀번호 재확인(api.reauth)이 차량 조회보다 먼저다.
"""
import json
import math

from flask import Blueprint, jsonify, render_template, request
from jinja2 import TemplateNotFound

from api.auth import page_login_required
from api.reauth import verify_admin_password
from api.vwap_api import admin_required
from core import car_manager
from core.car_manager import CarError, CarStoreCorrupt

car_bp = Blueprint("car", __name__)

MAX_BODY = 16 * 1024


def _now():
    """테스트가 고정 시각으로 바꿔 끼울 수 있게 한 곳으로 모은다."""
    return car_manager.now_kst()


def _fail(reason, http, **extra):
    body = {"status": "failed", "reason": reason}
    body.update(extra)
    return jsonify(body), http


def _reject_constant(name):
    raise ValueError("non-finite JSON constant: " + name)


def _parse_finite_float(text):
    value = float(text)
    if not math.isfinite(value):  # 1e999 -> inf
        raise ValueError("non-finite number")
    return value


def _read_json_body(limit=MAX_BODY):
    """(data, 오류 사유) — 오류 사유: None / 'too_large' / 'invalid_body'.
    flask_app._read_settlement_json() 과 같은 방식(정산 코드는 건드리지 않고 상한만 파라미터로 받는 사본)."""
    if request.content_length is not None and request.content_length > limit:
        return None, "too_large"
    if not request.is_json:
        return None, "invalid_body"
    stream = request.stream
    buf = bytearray()
    while len(buf) <= limit:  # chunked 전송도 상한+1바이트까지만 읽는다
        chunk = stream.read(limit + 1 - len(buf))
        if not chunk:
            break
        buf += chunk
    if len(buf) > limit:
        return None, "too_large"
    try:
        data = json.loads(bytes(buf), parse_constant=_reject_constant, parse_float=_parse_finite_float)
    except (RecursionError, ValueError):  # JSONDecodeError, UnicodeDecodeError, NaN/Infinity/1e999, 깊은 중첩
        return None, "invalid_body"
    if not isinstance(data, dict):
        return None, "invalid_body"
    return data, None


def _body_or_error():
    data, err = _read_json_body()
    if err == "too_large":
        return None, _fail("too_large", 413)
    if err:
        return None, _fail("invalid_body", 400)
    return data, None


def _not_found():
    return _fail("not_found", 404)


def _valid_id(value):
    return bool(car_manager.ID_RE.fullmatch(value or ""))


def _run(fn):
    """car_manager 호출 결과를 응답으로 바꾼다. fn 은 성공 시 응답 dict 를 돌려준다."""
    try:
        body = fn()
    except CarError as e:
        return jsonify(e.to_dict()), e.http
    except CarStoreCorrupt:
        return _fail("store_corrupt", 503)
    body["status"] = "success"
    return jsonify(body)


# --- 페이지 --------------------------------------------------------------------

@car_bp.route("/car")
@page_login_required
def car_page():
    # 템플릿에 데이터·토큰을 넣지 않는다(ADR-0011 D1). 화면 파일이 아직 없으면 안내만 낸다.
    try:
        return render_template("car.html")
    except TemplateNotFound:
        return "<!doctype html><meta charset=utf-8><title>내 차</title><p>내 차 화면이 아직 배포되지 않았습니다.</p>", 200


# --- 조회 ----------------------------------------------------------------------

@car_bp.route("/api/cars", methods=["GET"])
@admin_required
def api_cars_list():
    return _run(lambda: car_manager.list_for_api(_now()))


# --- 차량 ----------------------------------------------------------------------

@car_bp.route("/api/cars", methods=["POST"])
@admin_required
def api_car_add():
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"car": car_manager.add_car(data, _now())})


@car_bp.route("/api/cars/<car_id>", methods=["PUT"])
@admin_required
def api_car_update(car_id):
    if not _valid_id(car_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"car": car_manager.update_car(car_id, data, _now())})


@car_bp.route("/api/cars/<car_id>/delete", methods=["POST"])
@admin_required
def api_car_delete(car_id):
    """휴지통으로(재인증). 순서: 세션 -> 본문 -> 비밀번호(시도 제한 공유) -> 차량 조회 -> 저장."""
    if not _valid_id(car_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    password = data.get("password")
    outcome, retry_after = verify_admin_password(password if isinstance(password, str) else "")
    if outcome == "throttled":
        resp = jsonify({"status": "failed", "reason": "too_many_attempts", "retry_after": retry_after})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429
    if outcome != "ok":
        return _fail("invalid_password", 403)  # 401 이 아니다: 세션은 유효하고, 화면이 로그인으로 튕기면 안 된다
    return _run(lambda: car_manager.delete_car(car_id, _now()))


@car_bp.route("/api/cars/<car_id>/restore", methods=["POST"])
@admin_required
def api_car_restore(car_id):
    if not _valid_id(car_id):
        return _not_found()
    return _run(lambda: {"car": car_manager.restore_car(car_id, _now())})


# --- 관리 기록 -----------------------------------------------------------------

@car_bp.route("/api/cars/<car_id>/records", methods=["POST"])
@admin_required
def api_record_add(car_id):
    if not _valid_id(car_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err

    def op():
        record, car, updated = car_manager.add_record(car_id, data, _now())
        return {"record": record, "car": car, "odometer_updated": updated}
    return _run(op)


@car_bp.route("/api/car_records/<record_id>", methods=["PUT"])
@admin_required
def api_record_update(record_id):
    if not _valid_id(record_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err

    def op():
        record, car, updated = car_manager.update_record(record_id, data, _now())
        return {"record": record, "car": car, "odometer_updated": updated}
    return _run(op)


@car_bp.route("/api/car_records/<record_id>", methods=["DELETE"])
@admin_required
def api_record_delete(record_id):
    if not _valid_id(record_id):
        return _not_found()
    return _run(lambda: car_manager.delete_record(record_id, _now()))


@car_bp.route("/api/car_records/<record_id>/restore", methods=["POST"])
@admin_required
def api_record_restore(record_id):
    if not _valid_id(record_id):
        return _not_found()
    return _run(lambda: {"record": car_manager.restore_record(record_id, _now())})


# --- 예약(미래 일정) — 설계 10-8, ADR-0014 ------------------------------------------
# 인증·본문 규칙(JSON 객체만, 16KB)·id 형식 검사·응답 규약은 기록 라우트와 같다.
# restore / DELETE / reopen 은 본문을 읽지 않는다(되돌릴 수 있는 동작 + SameSite=Lax).

@car_bp.route("/api/cars/<car_id>/plans", methods=["POST"])
@admin_required
def api_plan_add(car_id):
    if not _valid_id(car_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"plan": car_manager.add_plan(car_id, data, _now())})


@car_bp.route("/api/car_plans/<plan_id>", methods=["PUT"])
@admin_required
def api_plan_update(plan_id):
    if not _valid_id(plan_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"plan": car_manager.update_plan(plan_id, data, _now())})


@car_bp.route("/api/car_plans/<plan_id>", methods=["DELETE"])
@admin_required
def api_plan_delete(plan_id):
    if not _valid_id(plan_id):
        return _not_found()
    return _run(lambda: car_manager.delete_plan(plan_id, _now()))


@car_bp.route("/api/car_plans/<plan_id>/restore", methods=["POST"])
@admin_required
def api_plan_restore(plan_id):
    if not _valid_id(plan_id):
        return _not_found()
    return _run(lambda: {"plan": car_manager.restore_plan(plan_id, _now())})


@car_bp.route("/api/car_plans/<plan_id>/complete", methods=["POST"])
@admin_required
def api_plan_complete(plan_id):
    """완료 처리 = 새 기록 생성. 본문은 기록 추가와 같은 형태(키가 없으면 기본값). 본문 자체는 JSON 객체여야 한다({} 가능)."""
    if not _valid_id(plan_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err

    def op():
        record, plan, car, updated = car_manager.complete_plan(plan_id, data, _now())
        return {"record": record, "plan": plan, "car": car, "odometer_updated": updated}
    return _run(op)


@car_bp.route("/api/car_plans/<plan_id>/reopen", methods=["POST"])
@admin_required
def api_plan_reopen(plan_id):
    if not _valid_id(plan_id):
        return _not_found()

    def op():
        plan, trashed = car_manager.reopen_plan(plan_id, _now())
        return {"plan": plan, "trashed_record_id": trashed}
    return _run(op)
