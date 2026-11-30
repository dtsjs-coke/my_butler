"""
내 차 점검 디스코드 알림 — 프로세스 내부 discord.ext.tasks 루프 (ADR-0013 결정 4, 설계 5장).

- 1시간마다 휴지통 정리 + 임박/기한 경과 예정 알림. 09:00~21:00(S9 로컬 시각)에만 전송.
- 로컬 /send HTTP 가 아니라 client.get_channel() 로 직접 보낸다(같은 프로세스).
- 중복 방지 상태는 data/car_alert_state.json (사용자 데이터 cars.json 과 별도 파일).
  잃어도 예정마다 최대 1번 다시 알림이 갈 뿐이라 .bak 은 두지 않고, 깨졌으면 빈 상태로 시작한다.
- 메시지에는 차량 별명·카테고리·날짜·주행거리만 넣는다(차량번호·메모·장소·비용 금지). 멘션은 allowed_mentions 로 막는다.
"""
import asyncio
import json
import os
from datetime import date

import discord
from discord.ext import tasks

from config.constants import CAR_CHANNEL_ID
from core import car_manager
from core.car_manager import CarError, CarStoreCorrupt

STATE_FILE = os.path.join(car_manager.DATA_DIR, "car_alert_state.json")

LOOP_MINUTES = 60          # 날짜 기준은 하루 단위, 주행거리 기준은 사용자가 고칠 때만 바뀌므로 1시간이면 충분
SEND_HOUR_START = 9        # 09:00 ~ 21:00 (S9 로컬 시각) 에만 전송
SEND_HOUR_END = 21
OVERDUE_REMIND_DAYS = 7    # 기한 경과가 계속되면 7일마다 1번 다시 알림. 0 이면 재알림 없음

EMBED_MAX_FIELDS = 25
EMBED_SAFE_CHARS = 5000    # Discord 한도 6,000자에 여유를 둔다
# 예약(미래 일정)은 7일 이내(또는 목표 500km 이내) → 전날 → 당일 → 지남 순으로 단계마다 1번씩 알린다(설계 10-6-2).
# 기록 예정은 upcoming/overdue 만 내므로 1 < 4 의 순서가 그대로라 기존 동작이 같다. 상태 파일에는 레벨 '이름'을 저장한다.
_LEVEL = {"upcoming": 1, "d1": 2, "today": 3, "overdue": 4}

_channel_missing_logged = False


def _log(message):
    print(f"[Car] {message}")


# ---------------------------------------------------------------------------
# 알림 상태 파일
# ---------------------------------------------------------------------------

def _empty_state():
    return {"version": 1, "sent": {}}


def load_alert_state():
    """없거나 깨졌으면 빈 상태(예외 없음). 사용자 데이터와 달리 잃어도 되는 파생 상태다."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("sent"), dict):
            return {"version": 1, "sent": {k: v for k, v in data["sent"].items() if isinstance(v, dict)}}
    except FileNotFoundError:
        pass
    except Exception:
        _log("알림 상태 파일을 읽지 못해 빈 상태로 시작합니다")
    return _empty_state()


def save_alert_state(state):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(tmp, STATE_FILE)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 순수 함수: 무엇을 보낼지 / 메시지 만들기
# ---------------------------------------------------------------------------

def select_alerts(items, state, today):
    """보낼 항목만 고른다(순수 함수). items 는 status 가 _LEVEL 에 있는 것(예약은 d1/today 포함), today 는 date."""
    sent = state.get("sent", {})
    out = []
    for it in items:
        level = _LEVEL.get(it["status"])
        if level is None:
            continue
        rec = sent.get(it["key"])
        if not rec:
            out.append(it)
            continue
        if level > _LEVEL.get(rec.get("level"), 0):
            out.append(it)
            continue
        if level == _LEVEL["overdue"] and OVERDUE_REMIND_DAYS > 0:
            try:
                last = date.fromisoformat(rec.get("sent_on"))
            except (TypeError, ValueError):
                out.append(it)  # 기록이 이상하면 다시 보낸다
                continue
            if (today - last).days >= OVERDUE_REMIND_DAYS:
                out.append(it)
    return out


def prune_state(state, active_keys):
    """이번 회차의 활성 예정·예약에 없는 키(기록 삭제·예정 완료·대체됨·예정/예약 변경·예약 완료·삭제)를 지운다."""
    return {"version": 1, "sent": {k: v for k, v in state.get("sent", {}).items() if k in active_keys}}


def _item_lines(it):
    lines = []
    if it["due_date"] is not None:
        d = it["remaining_days"]
        rel = "오늘" if d == 0 else (f"{d}일 남음" if d > 0 else f"{-d}일 지남")
        lines.append(f"예정일 {it['due_date']} ({rel})")
    if it["due_km"] is not None:
        cur, rem = it["car_odometer_km"], it["remaining_km"]
        if cur is None or rem is None:
            detail = "현재 주행거리 미입력"
        elif rem > 0:
            detail = f"현재 {cur:,}km, {rem:,}km 남음"
        else:
            detail = f"현재 {cur:,}km, {-rem:,}km 초과"
        lines.append(f"예정 {it['due_km']:,}km ({detail})")
    # 예약은 목표 km 가 있을 때만 주행거리 기준일 안내가 의미 있다(날짜만 있는 예약에는 군더더기)
    if it.get("odometer_stale") and (it.get("kind") != "plan" or it["due_km"] is not None):
        lines.append(f"※ 주행거리 기록 기준일 {it.get('odometer_updated_at') or '미상'} — 갱신하면 정확해집니다")
    return lines


def _sort_key(it):
    days = it["remaining_days"] if it["remaining_days"] is not None else 10 ** 9
    return (-_LEVEL.get(it["status"], 0), days, it["key"])


def build_alert_messages(items):
    """[(embed, 그 임베드에 담긴 items)] — 필드 25개·약 5,000자 이하로 나눈다. 차량번호·메모는 쓰지 않는다."""
    ordered = sorted(items, key=_sort_key)
    chunks, cur, size = [], [], 0
    for it in ordered:
        name, value = _field_for(it)
        add = len(name) + len(value)
        if cur and (len(cur) >= EMBED_MAX_FIELDS or size + add > EMBED_SAFE_CHARS):
            chunks.append(cur)
            cur, size = [], 0
        cur.append((it, name, value))
        size += add
    if cur:
        chunks.append(cur)
    out = []
    for chunk in chunks:
        overdue = any(it["status"] == "overdue" for it, _n, _v in chunk)
        embed = discord.Embed(title="🚗 자동차 점검 알림",
                              color=0xE74C3C if overdue else 0xF39C12)
        for _it, name, value in chunk:
            embed.add_field(name=name, value=value, inline=False)
        out.append((embed, [it for it, _n, _v in chunk]))
    return out


_PLAN_MARK = {"upcoming": "📅 [예약 임박]", "d1": "📅 [예약 내일]", "today": "📅 [예약 오늘]", "overdue": "🔴 [예약 지남]"}
_PLAN_DONE_HINT = "완료했다면 대시보드에서 '완료' 처리하세요"


def _field_for(it):
    """임베드 필드 (제목, 본문). 예약(kind == 'plan')과 기록 예정은 제목만 다르다. 장소·메모·비용·차량번호는 넣지 않는다."""
    if it.get("kind") != "plan":
        return _field_for_record(it)
    lines = _item_lines(it)
    if it["status"] == "overdue":
        lines.append(_PLAN_DONE_HINT)
    name = f"{_PLAN_MARK.get(it['status'], '📅 [예약]')} {it['nickname']} · {it['label']}"[:250]
    return name, "\n".join(lines)[:1000] or "-"


def _field_for_record(it):
    mark ="🔴 [기한 경과]" if it["status"] == "overdue" else "🟡 [임박]"
    name = f"{mark} {it['nickname']} · {it['label']}"[:250]
    value = "\n".join(_item_lines(it))[:1000] or "-"
    return name, value


# ---------------------------------------------------------------------------
# 루프
# ---------------------------------------------------------------------------

async def _cycle(client, now):
    global _channel_missing_logged

    # 1) 휴지통 정리 (파일 I/O 는 이벤트 루프 밖에서)
    try:
        await asyncio.to_thread(car_manager.purge_expired, now)
    except CarStoreCorrupt:
        _log("data/cars.json 손상 — cars.bak.json 확인. 이번 회차를 건너뜁니다")
        return
    except CarError as e:
        _log(f"휴지통 정리 실패: {e.reason}")

    # 2) 밤에는 보내지 않는다(다음 회차에 보냄)
    if not (SEND_HOUR_START <= now.hour < SEND_HOUR_END):
        return

    # 3) 활성 예정(기록 기반 주기) + 예약(미래 일정) 수집
    today = now.date()
    try:
        schedules = await asyncio.to_thread(car_manager.collect_active_schedules, today)
        schedules = schedules + await asyncio.to_thread(car_manager.collect_active_plans, today)
    except CarStoreCorrupt:
        _log("data/cars.json 손상 — cars.bak.json 확인. 이번 회차를 건너뜁니다")
        return  # 손상으로 목록을 못 읽은 회차에는 상태를 정리하지 않는다

    # 4) 보낼 것 선택 + 상태 정리
    state = load_alert_state()
    pruned = prune_state(state, {s["key"] for s in schedules})
    items = [s for s in schedules if s["status"] in _LEVEL]
    to_send = select_alerts(items, pruned, today)
    if not to_send:
        if pruned != state:
            await asyncio.to_thread(save_alert_state, pruned)
        return

    # 5) 채널 확인: 없으면 상태를 바꾸지 않고 끝(다음 회차 재시도). 같은 문제는 로그 1번만.
    channel = client.get_channel(CAR_CHANNEL_ID)
    if channel is None:
        if not _channel_missing_logged:
            _log(f"채널을 찾을 수 없음 (CAR_CHANNEL_ID={CAR_CHANNEL_ID}) — 봇이 그 채널을 볼 수 있는지 확인하세요")
            _channel_missing_logged = True
        return
    _channel_missing_logged = False

    # 6) 전송 — 성공한 항목만 상태에 기록
    sent_any = False
    for embed, chunk in build_alert_messages(to_send):
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            _log(f"알림 전송 실패: {type(e).__name__}")
            continue
        sent_any = True
        for it in chunk:
            pruned["sent"][it["key"]] = {"level": it["status"], "sent_on": today.isoformat()}
    if sent_any or pruned != state:
        await asyncio.to_thread(save_alert_state, pruned)


@tasks.loop(minutes=LOOP_MINUTES)
async def car_alert_loop(client):
    await client.wait_until_ready()
    try:
        await _cycle(client, car_manager.now_kst())
    except Exception as e:  # 루프는 절대 죽지 않게 (battery_guard 와 같음)
        _log(f"예상하지 못한 오류: {type(e).__name__}")


def start_car_alerts(client):
    """butler_pro.py on_ready() 의 `if not _tasks_started:` 블록 안에서 호출한다."""
    if not CAR_CHANNEL_ID:
        _log("자동차 점검 알림 꺼짐 (CAR_CHANNEL_ID=0)")
        return
    if not car_alert_loop.is_running():
        car_alert_loop.start(client)
        _log(f"🚗 자동차 점검 알림 루프 시작 ({LOOP_MINUTES}분 주기)")
