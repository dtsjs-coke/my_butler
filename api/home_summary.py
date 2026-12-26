"""
홈 화면의 "지금 확인할 일" 요약. 각 기능 모듈의 읽기 함수만 사용하며 아무것도 저장하지 않습니다.

한 항목을 읽지 못해도 나머지는 보여야 하므로, 항목마다 {"ok": bool, ...} 로 따로 돌려줍니다.
개인 정보가 들어 있으므로 라우트는 admin 세션에만 응답합니다.
"""
from datetime import datetime

from core import car_manager, card_manager
from core.subscription import service as subscription_service
from core.vwap.config_manager import VwapConfigManager

SUBSCRIPTION_AHEAD_DAYS = 30
SUBSCRIPTION_PAST_DAYS = 3
CAR_PLAN_AHEAD_DAYS = 60
ITEM_LIMIT = 8


def _section(name, build):
    try:
        items = build()
    except Exception as e:  # noqa: BLE001  한 항목의 실패가 화면 전체를 막지 않게
        print(f"[Home] {name} 요약 실패: {type(e).__name__}")
        return {"ok": False, "items": [], "total": 0}
    return {"ok": True, "items": items[:ITEM_LIMIT], "total": len(items)}


def _car_items():
    today = car_manager.now_kst().date()
    items = car_manager.collect_alert_items(today)
    items += [p for p in car_manager.collect_active_plans(today)
              if p["status"] in ("upcoming", "overdue")
              or (p["remaining_days"] is not None and p["remaining_days"] <= CAR_PLAN_AHEAD_DAYS)]
    # 기한이 지난 것을 먼저(주행거리로만 지난 항목은 날짜가 없음), 그다음 가까운 날짜 순
    items.sort(key=lambda i: (i["status"] != "overdue", i["remaining_days"] is None, i["remaining_days"] or 0))
    return [{"kind": i["kind"], "nickname": i["nickname"], "label": i["label"], "due_date": i["due_date"],
             "due_km": i["due_km"], "remaining_days": i["remaining_days"], "remaining_km": i["remaining_km"],
             "status": i["status"]} for i in items]


def _card_items():
    items = card_manager.collect_expiry_items(car_manager.now_kst().date())
    items.sort(key=lambda i: i["remaining_days"])
    return [{"issuer": i["issuer"], "name": i["name"], "expiry_ym": i["expiry_ym"],
             "remaining_days": i["remaining_days"]} for i in items]


def _subscription_items():
    today = car_manager.now_kst().date()
    data = subscription_service.load_yaml(subscription_service.SUBSCRIPTIONS_FILE).get("subscriptions") or {}
    items = []
    for subs in data.values():
        for item in subs or []:
            if not isinstance(item, dict):
                continue
            end = str(item.get("end_date") or "")
            try:
                days = (datetime.strptime(end, "%Y-%m-%d").date() - today).days
            except ValueError:
                continue
            if -SUBSCRIPTION_PAST_DAYS <= days <= SUBSCRIPTION_AHEAD_DAYS:
                items.append({"name": str(item.get("name") or "이름 없음"), "end_date": end, "remaining_days": days})
    items.sort(key=lambda i: i["remaining_days"])
    return items


def _bot_items():
    items = []
    try:
        from core.trading.status import home_items
        items = home_items()
    except Exception as e:  # noqa: BLE001  계좌를 읽지 못해도 예전 실거래가 멈춘 것은 보여야 합니다
        print(f"[Home] 주식 계좌 요약 실패: {type(e).__name__}")
        items.append({"name": "주식 계좌", "running": False, "auto_stopped": False, "reason": "상태를 읽지 못했습니다."})
    # 새 실제 계좌를 만들기 전에는, 예전 실거래가 멈춘 기록이 남아 있으면 한 줄 보여 줍니다
    halted = VwapConfigManager.load_config().get("real_auto_stop")
    if halted:
        try:
            from core.trading.status import get_live
            replaced = get_live().store.exists()
        except Exception:  # noqa: BLE001  모르면 보여 주는 쪽을 고릅니다
            replaced = False
        if not replaced:
            items.insert(0, {"name": "예전 실거래", "running": False, "auto_stopped": True,
                             "reason": str(halted.get("text") or "") if isinstance(halted, dict) else ""})
    return items


def build_summary():
    return {
        "car": _section("car", _car_items),
        "card": _section("card", _card_items),
        "subscription": _section("subscription", _subscription_items),
        "bot": _section("bot", _bot_items),
    }
