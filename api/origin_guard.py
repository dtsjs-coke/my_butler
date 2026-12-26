"""상태를 바꾸는 요청의 출처·형식·크기 확인 (설계 12.2장).

블루프린트의 before_request 에서 check_request() 를 한 번 부릅니다. GET·HEAD 는 상태를 바꾸지 않으므로 검사하지 않습니다.

- 출처: `Sec-Fetch-Site` 가 있으면 `same-origin` 이어야 합니다. 없으면 `Origin` 의 호스트(포트 포함)가
  `request.host` 와 같아야 합니다. 둘 다 없으면 거부합니다. `X-Forwarded-Host` 는 보지 않습니다.
- 형식: `Content-Type: application/json` 만 받습니다.
- 크기: 본문 64KB 이하. 확인한 본문은 g.request_body 에 둡니다.
"""
from urllib.parse import urlsplit

from flask import g, jsonify, request

MAX_BODY = 64 * 1024
SAFE_METHODS = frozenset({"GET", "HEAD"})


def error_response(status, code, message, fields=None, **extra):
    """{"ok":false,"error":{code, message, fields}} 모양의 응답."""
    error = {"code": code, "message": message, "fields": fields or [], **extra}
    return jsonify({"ok": False, "error": error}), status


def _same_origin() -> bool:
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None:
        return site == "same-origin"
    origin = request.headers.get("Origin")
    if not origin:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        return False
    return bool(parts.netloc) and parts.netloc.lower() == request.host.lower()


def _too_large():
    return error_response(413, "TOO_LARGE", "보낸 내용이 너무 큽니다.")


def _read_body():
    """상한까지만 읽습니다. 넘으면 None (길이를 알리지 않고 보내는 요청도 같음)."""
    if request.content_length is not None and request.content_length > MAX_BODY:
        return None
    stream, data = request.stream, bytearray()
    while len(data) <= MAX_BODY:
        chunk = stream.read(MAX_BODY + 1 - len(data))
        if not chunk:
            return bytes(data)
        data += chunk
    return None


def check_request():
    """통과하면 None, 아니면 거부 응답."""
    if request.method in SAFE_METHODS:
        return None
    if not _same_origin():
        return error_response(403, "BAD_ORIGIN", "이 화면에서 보낸 요청이 아니어서 거절했습니다. 새로고침 뒤 다시 해 주세요.")
    if request.mimetype != "application/json":
        return error_response(415, "BAD_CONTENT_TYPE", "요청 형식이 올바르지 않습니다.")
    body = _read_body()
    if body is None:
        return _too_large()
    g.request_body = body
    return None
