"""관리자 로그인의 무효화 상태 (ADR-0018).

세션 쿠키에는 로그인마다 다른 번호(sid)와 발급 당시의 세대(epoch)가 들어 있습니다. 서버는 두 가지만 기억합니다.
  - epoch   : 지금 유효한 세대. 비밀번호를 바꾸면 새 값이 되어, 예전 세대의 쿠키는 모두 무효가 됩니다.
  - revoked : 로그아웃한 sid -> 그 쿠키의 만료 시각. 만료가 지난 항목은 다음 로그아웃 때 지웁니다.

상태는 data/vwap_login_sessions.json 에 저장하고, 요청마다 읽지 않도록 메모리 사본으로 검사합니다(파일은 처음 한 번만 읽음).
이 파일을 쓰는 프로세스는 Butler 하나뿐이라는 전제입니다. 파일은 로그아웃·비밀번호 변경 때만 씁니다.
  - 파일 없음  : 아직 무효화한 적 없음 (기본 세대)
  - 파일 손상  : 무엇이 무효인지 알 수 없으므로 새 세대로 시작 -> 모든 로그인이 풀림 (안전한 쪽)
"""
import json
import logging
import os
import secrets
import threading
import time

logger = logging.getLogger("butler_auth")

FILE_NAME = "vwap_login_sessions.json"
INITIAL_EPOCH = "0"

_lock = threading.RLock()   # 락 순서: 이 락 -> config_manager._config_write_lock (반대 방향으로 잡지 않음)
_state = None               # (파일 경로, epoch, {sid: 만료 시각}). 바꿀 때는 튜플을 통째로 교체 -> 검사는 락 없이 읽음


def _path() -> str:
    import core.vwap.config_manager as cm   # 순환 import 방지. DATA_DIR 은 호출 시점에 읽음(테스트가 임시 폴더로 교체)
    return os.path.join(cm.DATA_DIR, FILE_NAME)


def _write(path: str, epoch: str, revoked: dict) -> bool:
    import core.vwap.config_manager as cm
    try:
        cm._write_json_atomic(path, {"epoch": epoch, "revoked": revoked})
        return True
    except Exception as e:
        logger.error(f"[로그인] 로그인 무효화 상태 저장 실패: {type(e).__name__}")
        return False


def _load(path: str) -> tuple:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        epoch = data["epoch"]
        if not isinstance(epoch, str) or not epoch:
            raise ValueError("epoch")
        return path, epoch, {str(sid): float(exp) for sid, exp in data["revoked"].items()}
    except FileNotFoundError:
        return path, INITIAL_EPOCH, {}
    except Exception as e:
        logger.error(f"[로그인] 로그인 무효화 상태를 읽지 못해 모든 로그인을 해제합니다: {type(e).__name__}")
        epoch = secrets.token_hex(16)
        _write(path, epoch, {})
        return path, epoch, {}


def _current() -> tuple:
    global _state
    path = _path()
    state = _state
    if state is None or state[0] != path:
        with _lock:
            if _state is None or _state[0] != path:
                _state = _load(path)
            state = _state
    return state


def current_epoch() -> str:
    return _current()[1]


def is_active(sid, epoch) -> bool:
    """로그아웃하지 않았고 지금 세대에 발급된 로그인인지."""
    if not isinstance(sid, str) or not sid or not isinstance(epoch, str):
        return False
    _, now_epoch, revoked = _current()
    return secrets.compare_digest(epoch.encode("utf-8"), now_epoch.encode("utf-8")) and sid not in revoked


def revoke(sid: str, expires_at: float) -> bool:
    """로그인 하나를 무효로 합니다. 메모리에는 항상 반영하고, 파일 저장 성공 여부를 돌려줍니다."""
    global _state
    with _lock:
        path, epoch, revoked = _current()
        now = time.time()
        revoked = {s: exp for s, exp in revoked.items() if exp > now}
        revoked[sid] = float(expires_at)
        _state = (path, epoch, revoked)
        return _write(path, epoch, revoked)


def revoke_all(commit) -> bool:
    """모든 로그인을 무효로 합니다. commit() 은 그 원인이 되는 저장(새 비밀번호)이며 성공하면 True 를 돌려줘야 합니다.

    순서: 새 세대를 파일에 저장 -> commit -> 메모리 교체.
      - 중간에 서버가 꺼지면 재시작 후 모두 다시 로그인할 뿐, 예전 로그인이 살아남지 않습니다.
      - 메모리를 마지막에 바꾸므로, 새 세대를 본 로그인 요청은 반드시 새 비밀번호로 검사받습니다.
    """
    global _state
    with _lock:
        path, old_epoch, old_revoked = _current()
        epoch = secrets.token_hex(16)
        if not _write(path, epoch, {}):
            return False
        if not commit():
            _write(path, old_epoch, old_revoked)
            return False
        _state = (path, epoch, {})
        return True


def _forget_memory():
    """(테스트용) 메모리 사본을 버려 서버 재시작 직후와 같은 상태로 만듭니다."""
    global _state
    with _lock:
        _state = None
