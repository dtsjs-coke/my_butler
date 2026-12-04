"""
카드 만료 디스코드 알림 — 프로세스 내부 discord.ext.tasks 루프 (ADR-0015 결정 5, 설계 12장).

core/car_alerts.py 의 구조를 **복사**한 별도 루프다(공용화하지 않음). 레벨·키·문구가 다르고, 한 상태 파일을 두 루프가 쓰면
"이번 회차 활성 키에 없는 키는 지움" 규칙 때문에 서로의 키를 지워 알림이 반복되기 때문이다.

- 1시간마다 휴지통·초안·고아 파일 정리 + 만료 임박/만료 카드 알림. 09:00~21:00(KST)에만 전송.
- 레벨 d60 < d30 < d7 < expired. 레벨이 올라갈 때 1회씩만 보내고, 만료 후 재알림은 없다(EXPIRED_REMIND_DAYS=0).
- 중복 방지 상태는 data/card_alert_state.json(사용자 데이터 cards.json 과 별도 파일). 키는 `card:<id>|<expiry_ym>` 라
  만료월을 갱신하면 키가 바뀌어 처음 단계부터 다시 시작한다. 잃어도 카드마다 현재 단계 1번씩 다시 알림이 갈 뿐이라
  .bak 은 두지 않고, 깨졌으면 빈 상태로 시작한다.
- 메시지에는 카드사·카드명·만료월·남은 일수만 넣는다(끝 4자리·메모·결제일·혜택 금지). 멘션은 allowed_mentions 로 막는다.
- 알림 채널: CARD_CHANNEL_ID (기본값 = 자동차점검 채널 CAR_CHANNEL_ID). 0 이면 알림 끔.
"""
import asyncio
import json
import os
from datetime import date

import discord
from discord.ext import tasks

from config.constants import CARD_CHANNEL_ID
from core import card_manager
from core.card_manager import CardError, CardStoreCorrupt

STATE_FILE = os.path.join(card_manager.DATA_DIR, "card_alert_state.json")

LOOP_MINUTES = 60
SEND_HOUR_START = 9        # 09:00 ~ 21:00 (KST) 에만 전송
SEND_HOUR_END = 21
EXPIRED_REMIND_DAYS = 0    # 만료 후 재알림 없음(새 카드로 갱신하거나 휴지통에 넣으면 끝). 필요하면 30 등으로

EMBED_MAX_FIELDS = 25
EMBED_SAFE_CHARS = 5000    # Discord 한도 6,000자에 여유를 둔다
_LEVEL = {"d60": 1, "d30": 2, "d7": 3, "expired": 4}

_channel_missing_logged = False


def _log(message):
    print(f"[Card] {message}")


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
    """보낼 항목만 고른다(순수 함수). 기록 없음 -> 보냄 / 현재 레벨 > 저장 레벨 -> 보냄 / 그 외 안 보냄
    (만료 후 재알림은 EXPIRED_REMIND_DAYS > 0 일 때만). today 는 date."""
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
        if level == _LEVEL["expired"] and EXPIRED_REMIND_DAYS > 0:
            try:
                last = date.fromisoformat(rec.get("sent_on"))
            except (TypeError, ValueError):
                out.append(it)  # 기록이 이상하면 다시 보낸다
                continue
            if (today - last).days >= EXPIRED_REMIND_DAYS:
                out.append(it)
    return out


def prune_state(state, active_keys):
    """이번 회차의 활성 키에 없는 것(카드 삭제·만료월 갱신·휴지통)을 지운다."""
    return {"version": 1, "sent": {k: v for k, v in state.get("sent", {}).items() if k in active_keys}}


_MARK = {"expired": "🔴 [만료됨]", "d7": "🟠 [D-7]", "d30": "🟠 [D-30]", "d60": "🟡 [D-60]"}


def _field_for(it):
    """임베드 필드 (제목, 본문). 카드사·카드명·만료월·남은 일수만 — 끝 4자리·메모·결제일·혜택은 넣지 않는다."""
    d = it["remaining_days"]
    rel = "오늘 만료" if d == 0 else (f"{d}일 남음" if d > 0 else f"{-d}일 지남")
    value = f"{it['expiry_ym']} 만료 ({rel})"
    if it["status"] == "expired":
        value += " · 새 카드를 받았다면 대시보드에서 만료월을 갱신하세요"
    name = f"{_MARK.get(it['status'], '💳')} {it['issuer']} {it['name']}"[:250]
    return name, value[:1000]


def _sort_key(it):
    return (-_LEVEL.get(it["status"], 0), it["remaining_days"] if it["remaining_days"] is not None else 10 ** 9, it["key"])


def build_alert_messages(items):
    """[(embed, 그 임베드에 담긴 items)] — 필드 25개·약 5,000자 이하로 나눈다."""
    chunks, cur, size = [], [], 0
    for it in sorted(items, key=_sort_key):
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
        red = any(it["status"] in ("expired", "d7") for it, _n, _v in chunk)
        embed = discord.Embed(title="💳 카드 만료 알림", color=0xE74C3C if red else 0xF39C12)
        for _it, name, value in chunk:
            embed.add_field(name=name, value=value, inline=False)
        out.append((embed, [it for it, _n, _v in chunk]))
    return out


# ---------------------------------------------------------------------------
# 루프
# ---------------------------------------------------------------------------

async def _cycle(client, now):
    global _channel_missing_logged

    # 1) 휴지통·초안·고아 파일 정리 (파일 I/O 는 이벤트 루프 밖에서)
    try:
        await asyncio.to_thread(card_manager.purge_expired, now)
    except CardStoreCorrupt:
        _log("data/cards.json 손상 — cards.bak.json 확인. 이번 회차를 건너뜁니다")
        return
    except CardError as e:
        _log(f"정리 실패: {e.reason}")

    # 2) 밤에는 보내지 않는다(다음 회차에 보냄)
    if not (SEND_HOUR_START <= now.hour < SEND_HOUR_END):
        return

    # 3) 만료 알림 대상 수집
    today = now.date()
    try:
        items = await asyncio.to_thread(card_manager.collect_expiry_items, today)
    except CardStoreCorrupt:
        _log("data/cards.json 손상 — cards.bak.json 확인. 이번 회차를 건너뜁니다")
        return  # 손상으로 목록을 못 읽은 회차에는 상태를 정리하지 않는다

    # 4) 보낼 것 선택 + 상태 정리
    state = load_alert_state()
    pruned = prune_state(state, {i["key"] for i in items})
    to_send = select_alerts(items, pruned, today)
    if not to_send:
        if pruned != state:
            await asyncio.to_thread(save_alert_state, pruned)
        return

    # 5) 채널 확인: 없으면 상태를 바꾸지 않고 끝(다음 회차 재시도). 같은 문제는 로그 1번만.
    channel = client.get_channel(CARD_CHANNEL_ID)
    if channel is None:
        if not _channel_missing_logged:
            _log(f"채널을 찾을 수 없음 (CARD_CHANNEL_ID={CARD_CHANNEL_ID}) — 봇이 그 채널을 볼 수 있는지 확인하세요")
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
async def card_alert_loop(client):
    await client.wait_until_ready()
    try:
        await _cycle(client, card_manager.now_kst())
    except Exception as e:  # 루프는 절대 죽지 않게 (car_alerts·battery_guard 와 같음)
        _log(f"예상하지 못한 오류: {type(e).__name__}")


def start_card_alerts(client):
    """butler_pro.py on_ready() 의 `if not _tasks_started:` 블록 안에서 start_car_alerts 바로 다음에 호출한다."""
    if not CARD_CHANNEL_ID:
        _log("카드 만료 알림 꺼짐 (CARD_CHANNEL_ID=0)")
        return
    if not card_alert_loop.is_running():
        card_alert_loop.start(client)
        _log(f"💳 카드 만료 알림 루프 시작 ({LOOP_MINUTES}분 주기)")
