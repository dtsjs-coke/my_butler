"""차량 삭제 등 '되돌리기 어려운 동작' 직전의 비밀번호 재확인 (ADR-0013 결정 3).

/vwap/login 과 같은 시도 제한 인스턴스(api.vwap_api.login_throttle)를 같은 키·같은 예외 규칙으로 쓴다.
별도 인스턴스를 만들면 시도 예산이 둘로 늘어나 로그인 제한을 우회하는 대입 경로가 된다.
"""
from flask import request

from api import auth as butler_auth
from api import login_throttle as login_throttle_mod
from core.vwap.config_manager import VwapConfigManager
from core.vwap.crypto import VwapCrypto


def verify_admin_password(password):
    """Returns ("ok", 0) | ("invalid", 0) | ("throttled", retry_after_sec)."""
    # 이름을 복사해 import 하지 않는다: 호출 시점에 모듈 속성으로 읽어야 테스트가 바꿔 끼운 인스턴스를 본다.
    from api import vwap_api
    throttle = vwap_api.login_throttle
    key = login_throttle_mod.client_key(request.headers, request.remote_addr)
    allowed, retry_after, ticket = throttle.acquire(key, exempt_global=butler_auth.is_direct_local_request())
    if not allowed:
        return "throttled", retry_after
    ok = False
    try:
        stored = VwapConfigManager.load_config().get("admin_password_hash") or ""
        ok, _needs_rehash = VwapCrypto.verify_password(password, stored)
    finally:
        throttle.report(key, ticket, ok)
    return ("ok" if ok else "invalid"), 0
