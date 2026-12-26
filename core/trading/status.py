"""가상 계좌와 실제 계좌를 서버의 나머지와 잇는 곳 (설계 12.4장). 저장소와 실행기는 프로세스에 하나씩입니다.

- 서버 시작: start_all()    홈 요약: home_items()    API: get_store(), get_hub(), 실거래는 get_live()
- 계좌가 하나도 없으면 파일을 만들지 않고, 스레드도 켜지 않습니다.
"""
from __future__ import annotations

import logging
import threading

from core.trading.accounts import AccountStore
from core.trading.live_orders import AID, RealStore
from core.trading.live_runner import LiveHub
from core.trading.paper_runner import PaperHub

logger = logging.getLogger("vwap_bot")

_lock = threading.Lock()
_hub: PaperHub | None = None
_live: LiveHub | None = None


def get_hub() -> PaperHub:
    global _hub
    with _lock:
        if _hub is None:
            from core.vwap.events import notifier       # 옛 봇과 같은 알림 줄(보내기는 그쪽 스레드가 함)
            _hub = PaperHub(AccountStore(), notifier=notifier)
        return _hub


def get_live() -> LiveHub:
    """실제 계좌의 실행기. 계좌를 만들기 전에도 부를 수 있습니다(파일을 만들지 않음). 폴더는 가상 계좌와 같습니다."""
    global _live
    root = get_store().root
    with _lock:
        if _live is None:
            from core.vwap.events import notifier
            _live = LiveHub(RealStore(root), notifier=notifier)
        return _live


def get_store() -> AccountStore:
    return get_hub().store


def start_all() -> None:
    """서버가 뜰 때 한 번. 켜져 있던 계좌를 이어서 돌립니다. 자동 정지된 계좌는 켜지 않습니다."""
    from core.trading.toss_client import get_toss_client
    hub = get_hub()
    get_toss_client().on_conflict = hub.events.toss_conflict
    try:
        hub.store.purge_trash()
    except Exception as e:  # noqa: BLE001  휴지통 정리 때문에 계좌가 멈춰 있지 않게
        logger.error(f"[가상 계좌] 지운 계좌 정리 실패({type(e).__name__})")
    hub.enable_thread()
    try:
        get_live().restore()
    except Exception as e:  # noqa: BLE001  실거래를 잇지 못해도 가상 계좌와 서버는 그대로 돕니다
        logger.critical(f"[실거래] 이어서 시작하지 못했습니다({type(e).__name__})", exc_info=e)
        hub.events.live(AID, "실거래", "CRASH", "서버가 다시 켜졌지만 실거래를 이어서 시작하지 못했습니다. 손절도 멈춘 상태입니다. 화면에서 확인해 주세요.")


def home_items() -> list[dict]:
    """홈 화면의 한 줄들: [{"name", "running", "auto_stopped", "reason"}]. 자동으로 멈춘 계좌, 켜진 계좌, 꺼진 계좌 순서입니다.
    보관한 계좌는 빼고, 돌고 있으면 reason 은 비웁니다."""
    hub = get_hub()
    out = []
    for item in hub.overview():
        if item["archived"]:
            continue
        running = item["running"] and hub.thread_alive()
        out.append({"name": item["name"], "running": running, "auto_stopped": bool(item["auto_stop"]),
                    "reason": "" if running else item["reason"]})
    live = get_live()
    if live.store.exists():                 # 실제 계좌는 만든 뒤에만 보입니다
        live.check_thread()
        item = next(iter(live.overview()), None)
        if item is not None:
            running = item["running"] and live.thread_alive()
            out.append({"name": f"실거래 · {item['name']}" if item["name"] != "실거래" else "실거래", "running": running,
                        "auto_stopped": bool(item["auto_stop"]), "reason": "" if running else item["reason"]})
    return sorted(out, key=lambda i: 0 if i["auto_stopped"] else 1 if i["running"] else 2)
