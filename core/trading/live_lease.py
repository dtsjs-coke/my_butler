"""옛 실거래 봇과 새 실거래가 함께 켜지지 않게 하는 자리표 (설계 9.4장, ADR-0021).

    ok, why = acquire("new")            # 켜기 직전. 거절되면 why 는 사용자에게 보여 줄 문장
    ... 켜짐 저장, 스레드 시작 ...
    finish("new", started=True)         # 성공이든 실패든 반드시 부릅니다
    release("new")                      # 완전히 끈 뒤

- 켜는 동안(acquire ~ finish)에는 다른 쪽이 켤 수 없습니다. 그 뒤에는 저장된 가동 표시와 살아 있는지(register)를 봅니다.
- 다른 쪽의 표시를 읽을 수 없으면 켜져 있을지도 모르는 것으로 보고 거절합니다.
- 서버가 뜰 때(restoring=True) 둘 다 켜짐으로 저장돼 있으면 둘 다 켜지 않습니다.
- 프로세스가 둘인 경우는 live.lock 파일 잠금으로 막습니다. fcntl 이 없는 환경(Windows)에서는 생략합니다.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Callable

try:
    import fcntl
except ImportError:                     # Windows
    fcntl = None

from core.trading.accounts import DEFAULT_ROOT

logger = logging.getLogger("vwap_bot")

FOLDER = os.path.join(DEFAULT_ROOT, "real")     # 새 실거래 계좌의 폴더
KINDS = ("legacy", "new")
_NAMES = {"legacy": "예전 실거래 봇", "new": "새 실거래"}
BOTH = "예전 실거래 봇과 새 실거래가 둘 다 켜짐으로 저장돼 있어 둘 다 켜지 않았습니다. 가진 종목의 손절도 멈춘 상태입니다. 토스 앱에서 보유 종목을 확인한 뒤 새 실거래를 켜 주세요."
OTHER_PROCESS = "다른 곳에서 실거래가 이미 돌고 있어 켤 수 없습니다. 서버가 두 개 켜져 있지 않은지 확인해 주세요."

_lock = threading.RLock()
_alive: dict[str, Callable[[], bool]] = {}
_starting: set[str] = set()
_conflict = False
_file = None


def register(kind: str, alive: Callable[[], bool]) -> None:
    """이 프로세스에서 그쪽이 지금 돌고 있는지 답하는 함수를 등록합니다."""
    _alive[kind] = alive


def _read(path: str) -> dict | None:
    """파일이 없으면 {}, 읽을 수 없으면 None."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def _saved(kind: str) -> bool | None:
    """켜짐으로 저장돼 있는지. 자동으로 멈춘 기록이 있으면 꺼진 것입니다. None = 알 수 없음."""
    if kind == "new":
        data, prefix = _read(os.path.join(FOLDER, "run.json")), ""
        key = "running"
    else:
        from core.vwap import config_manager
        data, prefix = _read(config_manager.CONFIG_PATH), "real_"
        key = "real_is_running"
    return None if data is None else bool(data.get(key)) and not data.get(prefix + "auto_stop")


def _is_alive(kind: str) -> bool:
    probe = _alive.get(kind)
    if probe is None:
        return False
    try:
        return bool(probe())
    except Exception as e:  # noqa: BLE001  확실하지 않으면 돌고 있는 것으로 봅니다
        logger.error(f"[실거래] 가동 여부를 확인하지 못했습니다({type(e).__name__})")
        return True


def _take_file() -> bool:
    global _file
    if _file is not None or fcntl is None or not os.path.isdir(FOLDER):
        return True
    try:
        opened = open(os.path.join(FOLDER, "live.lock"), "a", encoding="utf-8")
    except OSError as e:
        logger.error(f"[실거래] 잠금 파일을 열지 못했습니다({type(e).__name__})")
        return False
    try:
        fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        opened.close()
        return False
    _file = opened
    return True


def _drop_file() -> None:
    global _file
    if _file is not None and not _starting and not any(_is_alive(kind) for kind in KINDS):
        _file.close()
        _file = None


def _refusal(kind: str) -> str:
    other = KINDS[1 - KINDS.index(kind)]
    if other in _starting or _is_alive(other) or _saved(other):
        if other == "legacy":       # 서버가 뜰 때 꺼짐으로 바꾸지 못하고 남은 표시. 예전 봇을 끄는 화면은 이제 없습니다
            return "예전 실거래 봇이 켜짐으로 남아 있어 켤 수 없습니다. 서버를 다시 켜면 정리됩니다. 그래도 같으면 저장 공간이 남아 있는지 확인해 주세요."
        return "새 실거래가 켜져 있어 예전 실거래 봇을 켤 수 없습니다. 먼저 꺼 주세요."
    if _saved(other) is None:
        return f"{_NAMES[other]}{'이' if other == 'legacy' else '가'} 켜져 있는지 확인할 수 없어 켜지 않았습니다. 설정 파일이 깨지지 않았는지 확인해 주세요."
    return ""


def check(kind: str) -> tuple[bool, str]:
    """켤 수 있는지만 봅니다. 자리를 잡지 않습니다."""
    with _lock:
        why = _refusal(kind)
        if not why and _file is None:
            if not _take_file():
                why = OTHER_PROCESS
            _drop_file()
        return not why, why


def acquire(kind: str, restoring: bool = False) -> tuple[bool, str]:
    """켤 자리를 잡습니다. (True, "") 이면 켠 뒤 finish 를 불러야 합니다."""
    global _conflict
    if kind not in KINDS:
        raise ValueError(kind)
    with _lock:
        if restoring and (_conflict or (_saved("legacy") and _saved("new"))):
            if not _conflict:
                logger.critical(f"[실거래] {BOTH}")
            _conflict = True
            return False, BOTH
        why = _refusal(kind)
        if not why and not _take_file():
            why = OTHER_PROCESS
        if why:
            return False, why
        _starting.add(kind)
        return True, ""


def finish(kind: str, started: bool) -> None:
    with _lock:
        _starting.discard(kind)
        if not started:
            _drop_file()


def release(kind: str) -> None:
    """이쪽이 완전히 꺼졌음을 알립니다. 켜는 중이거나 다른 쪽이 돌고 있으면 파일 잠금은 그대로 둡니다."""
    with _lock:
        _drop_file()
