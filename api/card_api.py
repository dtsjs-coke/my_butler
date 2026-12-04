"""
카드 관리(/card) Flask Blueprint — 라우트만 두고 로직은 core.card_manager / core.card_docs 에 위임한다.

설계 문서: docs/card_manager_design.md 7장   관련 ADR: ADR-0015, ADR-0013, ADR-0011

- 페이지 /card 는 page_login_required, 모든 /api/cards*·/api/card_* 는 vwap_api.admin_required(세션 전용).
  API 토큰(X-Butler-Token)으로는 접근할 수 없다(설계 0-4).
- 본문은 Content-Type: application/json 의 JSON 객체만 받는다(16KB 상한, 초안 확정만 64KB). AI 를 부르는 라우트도 JSON 본문을
  요구한다(브라우저의 단순 폼 요청으로는 호출되지 않게 — 비용이 드는 동작).
- 카드 삭제는 비밀번호 재확인(api.reauth)이 카드 조회보다 먼저다.
- 업로드(multipart)는 request.files 에 손대기 **전에** Content-Length 로 크기를 거절한다(설계 4-1).
- 응답·로그에 요청 본문·프롬프트·키를 남기지 않는다.
"""
import json
import math

from flask import Blueprint, jsonify, render_template, request
from jinja2 import TemplateNotFound
from werkzeug.exceptions import RequestEntityTooLarge

from api.auth import page_login_required
from api.reauth import verify_admin_password
from api.vwap_api import admin_required
from core import card_docs, card_manager
from core.card_manager import CardError, CardStoreCorrupt

card_bp = Blueprint("card", __name__)

MAX_BODY = 16 * 1024
MAX_CONFIRM_BODY = 64 * 1024            # 초안 확정: 항목 40개 × 수정 내용 (설계 3-1)
MAX_REQUEST = card_docs.MAX_UPLOAD_BYTES + 64 * 1024     # multipart 경계·헤더 여유 (설계 4-1)


def _now():
    """테스트가 고정 시각으로 바꿔 끼울 수 있게 한 곳으로 모은다."""
    return card_manager.now_kst()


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
    """(data, 오류 사유) — 오류 사유: None / 'too_large' / 'invalid_body'. car_api._read_json_body 의 사본(공용화 리팩터링은 이번 범위 아님)."""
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


def _body_or_error(limit=MAX_BODY):
    data, err = _read_json_body(limit)
    if err == "too_large":
        return None, _fail("too_large", 413)
    if err:
        return None, _fail("invalid_body", 400)
    return data, None


def _not_found():
    return _fail("not_found", 404)


def _valid_id(value):
    return bool(card_manager.ID_RE.fullmatch(value or ""))


def _run(fn):
    """card_manager 호출 결과를 응답으로 바꾼다. fn 은 성공 시 응답 dict 를 돌려준다.
    CardError 의 extra(retry_after, limit, doc_id, search_model, message ...)는 응답에 그대로 붙고, 429 면 Retry-After 헤더도 준다."""
    try:
        body = fn()
    except CardError as e:
        resp = jsonify(e.to_dict())
        if e.http == 429 and isinstance(e.extra.get("retry_after"), int):
            resp.headers["Retry-After"] = str(e.extra["retry_after"])
        return resp, e.http
    except CardStoreCorrupt:
        return _fail("store_corrupt", 503)
    body["status"] = "success"
    return jsonify(body)


# --- 페이지 --------------------------------------------------------------------

@card_bp.route("/card")
@page_login_required
def card_page():
    # 템플릿에 데이터·토큰을 넣지 않는다(ADR-0011 D1). 화면 파일이 아직 없으면 안내만 낸다.
    try:
        return render_template("card.html")
    except TemplateNotFound:
        return "<!doctype html><meta charset=utf-8><title>카드</title><p>카드 화면이 아직 배포되지 않았습니다.</p>", 200


# --- 조회 ----------------------------------------------------------------------

@card_bp.route("/api/cards", methods=["GET"])
@admin_required
def api_cards_list():
    return _run(lambda: card_manager.list_for_api(_now()))


# --- 카드 ----------------------------------------------------------------------

@card_bp.route("/api/cards", methods=["POST"])
@admin_required
def api_card_add():
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"card": card_manager.add_card(data, _now())})


@card_bp.route("/api/cards/<card_id>", methods=["PUT"])
@admin_required
def api_card_update(card_id):
    if not _valid_id(card_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"card": card_manager.update_card(card_id, data, _now())})


@card_bp.route("/api/cards/<card_id>/delete", methods=["POST"])
@admin_required
def api_card_delete(card_id):
    """휴지통으로(재인증). 순서: 세션 -> 본문 -> 비밀번호(시도 제한 공유) -> 카드 조회 -> 저장."""
    if not _valid_id(card_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    password = data.get("password")      # 이 경로에서만 password 키를 허용한다(설계 3-3)
    outcome, retry_after = verify_admin_password(password if isinstance(password, str) else "")
    if outcome == "throttled":
        resp = jsonify({"status": "failed", "reason": "too_many_attempts", "retry_after": retry_after})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429
    if outcome != "ok":
        return _fail("invalid_password", 403)  # 401 이 아니다: 세션은 유효하고, 화면이 로그인으로 튕기면 안 된다
    return _run(lambda: card_manager.delete_card(card_id, _now()))


@card_bp.route("/api/cards/<card_id>/restore", methods=["POST"])
@admin_required
def api_card_restore(card_id):
    if not _valid_id(card_id):
        return _not_found()
    return _run(lambda: {"card": card_manager.restore_card(card_id, _now())})


# --- AI: 혜택 찾기 / 문서 추출 / 초안 ------------------------------------------------

@card_bp.route("/api/cards/<card_id>/benefit_search", methods=["POST"])
@admin_required
def api_benefit_search(card_id):
    if not _valid_id(card_id):
        return _not_found()
    data, err = _body_or_error()       # 본문 {} — JSON 을 요구해 단순 폼 요청으로는 과금 동작을 못 일으키게 한다
    if err:
        return err
    return _run(lambda: card_manager.search_benefits(card_id, _now()))


@card_bp.route("/api/cards/<card_id>/benefit_extract", methods=["POST"])
@admin_required
def api_benefit_extract(card_id):
    if not _valid_id(card_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err

    def op():
        card_manager.reject_forbidden_keys(data)
        doc_id = data.get("doc_id")
        if not isinstance(doc_id, str):
            raise CardError("invalid_field", 400, "doc_id", "required" if doc_id is None else "type")
        return card_manager.extract_benefits(card_id, doc_id, _now())     # 형식이 이상한 doc_id 는 404
    return _run(op)


@card_bp.route("/api/card_drafts/<draft_id>", methods=["GET"])
@admin_required
def api_draft_get(draft_id):
    if not _valid_id(draft_id):
        return _not_found()
    return _run(lambda: {"draft": card_manager.get_draft(draft_id, _now())})


@card_bp.route("/api/card_drafts/<draft_id>", methods=["DELETE"])
@admin_required
def api_draft_discard(draft_id):
    if not _valid_id(draft_id):
        return _not_found()
    return _run(lambda: card_manager.discard_draft(draft_id, _now()))


@card_bp.route("/api/card_drafts/<draft_id>/structure", methods=["POST"])
@admin_required
def api_draft_structure(draft_id):
    if not _valid_id(draft_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: card_manager.structure_draft(draft_id, _now()))


@card_bp.route("/api/card_drafts/<draft_id>/confirm", methods=["POST"])
@admin_required
def api_draft_confirm(draft_id):
    if not _valid_id(draft_id):
        return _not_found()
    data, err = _body_or_error(MAX_CONFIRM_BODY)
    if err:
        return err
    return _run(lambda: card_manager.confirm_draft(draft_id, data, _now()))


# --- 확정 혜택 -----------------------------------------------------------------

@card_bp.route("/api/cards/<card_id>/benefits", methods=["POST"])
@admin_required
def api_benefit_add(card_id):
    if not _valid_id(card_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"benefit": card_manager.add_benefit(card_id, data, _now())})


@card_bp.route("/api/card_benefits/<benefit_id>", methods=["PUT"])
@admin_required
def api_benefit_update(benefit_id):
    if not _valid_id(benefit_id):
        return _not_found()
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: {"benefit": card_manager.update_benefit(benefit_id, data, _now())})


@card_bp.route("/api/card_benefits/<benefit_id>", methods=["DELETE"])
@admin_required
def api_benefit_delete(benefit_id):
    if not _valid_id(benefit_id):
        return _not_found()
    return _run(lambda: card_manager.delete_benefit(benefit_id, _now()))


@card_bp.route("/api/card_benefits/<benefit_id>/restore", methods=["POST"])
@admin_required
def api_benefit_restore(benefit_id):
    if not _valid_id(benefit_id):
        return _not_found()
    return _run(lambda: {"benefit": card_manager.restore_benefit(benefit_id, _now())})


# --- 문서 ----------------------------------------------------------------------

def _upload_file():
    """업로드 파일 객체. request.files 는 처음 접근할 때 본문 전체를 받아 버리므로 크기 검사 **뒤에만** 부른다(테스트가 호출 순서를 확인)."""
    return request.files.get("file")


@card_bp.route("/api/cards/<card_id>/documents", methods=["POST"])
@admin_required
def api_doc_upload(card_id):
    if not _valid_id(card_id):
        return _not_found()
    if request.content_length is None:     # chunked 업로드는 상한 검사를 할 수 없어 받지 않는다
        return _fail("length_required", 411)
    if request.content_length > MAX_REQUEST:
        return _fail("file_too_large", 413)
    try:
        request.max_content_length = MAX_REQUEST      # Flask 3.1+: 요청별 상한(넘으면 413) — 이중 방어
    except AttributeError:
        pass
    try:
        file = _upload_file()
    except RequestEntityTooLarge:
        return _fail("file_too_large", 413)
    if file is None or not file.filename:
        return _fail("missing_file", 400)
    raw = file.read(card_docs.MAX_UPLOAD_BYTES + 1)
    if len(raw) > card_docs.MAX_UPLOAD_BYTES:
        return _fail("file_too_large", 413)
    return _run(lambda: card_docs.process_upload(card_id, file.filename, raw, _now()))


@card_bp.route("/api/card_documents/<doc_id>", methods=["GET"])
@admin_required
def api_doc_get(doc_id):
    if not _valid_id(doc_id):
        return _not_found()
    return _run(lambda: card_manager.get_document(doc_id, _now()))


@card_bp.route("/api/card_documents/<doc_id>", methods=["DELETE"])
@admin_required
def api_doc_delete(doc_id):
    if not _valid_id(doc_id):
        return _not_found()
    return _run(lambda: card_manager.delete_document(doc_id, _now()))


@card_bp.route("/api/card_documents/<doc_id>/restore", methods=["POST"])
@admin_required
def api_doc_restore(doc_id):
    if not _valid_id(doc_id):
        return _not_found()
    return _run(lambda: {"document": card_manager.restore_document(doc_id, _now())})


# --- 질문 ----------------------------------------------------------------------

@card_bp.route("/api/cards/ask", methods=["POST"])
@admin_required
def api_card_ask():
    data, err = _body_or_error()
    if err:
        return err
    return _run(lambda: card_manager.ask(data, _now()))
