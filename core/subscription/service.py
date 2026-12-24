import os
import tempfile
import threading
import yaml
import requests
import asyncio
import aiohttp
from datetime import datetime, date

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
SUBSCRIPTIONS_FILE = os.path.join(DATA_DIR, "subscriptions.yaml")
USERS_FILE = os.path.join(DATA_DIR, "users.yaml")

# 구독 파일의 읽기-수정-쓰기를 묶는 잠금 (알림 기록과 API 저장이 같이 씀)
SUBSCRIPTIONS_LOCK = threading.RLock()

def merge_notify_sent(current_items, new_items):
    """저장 요청의 notify_sent 에 서버의 기록을 합칩니다. 만료일이 바뀐 항목은 새로 알려야 하므로 합치지 않습니다."""
    if not isinstance(current_items, list) or not isinstance(new_items, list):
        return new_items

    def key(item):
        return (item.get("id") or item.get("name"), item.get("end_date"))

    server = {key(i): i.get("notify_sent") or [] for i in current_items if isinstance(i, dict)}
    for item in new_items:
        if not isinstance(item, dict):
            continue
        recorded = server.get(key(item))
        if not recorded:
            continue
        sent = list(item.get("notify_sent") or [])
        known = {str(t).rstrip("d") for t in sent}
        sent += [t for t in recorded if str(t).rstrip("d") not in known]
        item["notify_sent"] = sent
    return new_items

def load_yaml(file_path):
    if not os.path.exists(file_path):
        return {}
    with open(file_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}

def save_yaml(file_path, data):
    directory = os.path.dirname(file_path)
    os.makedirs(directory, exist_ok=True)
    # 임시 파일에 다 쓴 뒤 교체 (쓰다가 끊겨도 기존 파일이 남음)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, allow_unicode=True)
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

# 만료 며칠 전에 알릴지 (일)
THRESHOLDS = [30, 7, 1, 0]
# 만료된 뒤에는 이 일수까지만 한 번 알림
EXPIRED_NOTICE_DAYS = 3

def _item_key(item):
    return (item.get("id"), item.get("name"), item.get("end_date"), item.get("price"))

class SubscriptionService:
    def __init__(self, telegram_token=None, discord_client=None, chat_channel_id=None):
        self.telegram_token = telegram_token or os.getenv("TELEGRAM_BOT_TOKEN")
        self.discord_client = discord_client
        self.chat_channel_id = chat_channel_id or int(os.getenv("CHAT_CHANNEL_ID", 0))

    def check_notifications(self):
        """지금 보내야 하는 구독 알림 목록. 저장은 하지 않음(전송에 성공한 뒤 mark_sent 로 기록)."""
        users_data = load_yaml(USERS_FILE).get("users", [])
        subscriptions_data = load_yaml(SUBSCRIPTIONS_FILE).get("subscriptions", {})
        today = date.today()
        notifications = []

        # 유저 ID별 텔레그램 ID 매핑
        user_telegram_map = {u["id"]: u.get("telegram_chat_id") for u in users_data}

        for user_id, items in subscriptions_data.items():
            telegram_chat_id = user_telegram_map.get(user_id)

            for item in items:
                end_date_str = item.get("end_date")
                if not end_date_str or end_date_str == '9999-12-31':
                    continue

                try:
                    end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
                except ValueError:
                    continue

                days_left = (end_date - today).days
                if days_left < -EXPIRED_NOTICE_DAYS:
                    continue

                passed = [t for t in THRESHOLDS if days_left <= t]
                if not passed:
                    continue

                # 데이터에는 30 또는 "30d" 두 형식이 있을 수 있음. 가장 급한 기준을 이미 보냈으면 끝
                sent = item.get("notify_sent") or []
                urgent = min(passed)
                if urgent in sent or f"{urgent}d" in sent:
                    continue

                notifications.append({
                    "telegram_chat_id": telegram_chat_id,
                    "message": self._format_message(item, days_left),
                    "user_id": user_id,
                    "item_key": _item_key(item),
                    "thresholds": passed,
                })

        return notifications

    def mark_sent(self, note):
        """전송한 알림을 기록. 전송하는 동안 바뀐 내용을 덮어쓰지 않도록 파일을 다시 읽어 반영."""
        with SUBSCRIPTIONS_LOCK:
            self._mark_sent_locked(note)

    def _mark_sent_locked(self, note):
        data = load_yaml(SUBSCRIPTIONS_FILE)
        updated = False
        for item in data.get("subscriptions", {}).get(note["user_id"], []):
            if _item_key(item) != note["item_key"]:
                continue
            sent = item.get("notify_sent") or []
            for t in note["thresholds"]:
                if t not in sent and f"{t}d" not in sent:
                    sent.append(t)
                    updated = True
            item["notify_sent"] = sent
        if updated:
            save_yaml(SUBSCRIPTIONS_FILE, data)

    def _format_message(self, item, days_left):
        name = item.get("name", "알 수 없는 서비스")
        price = item.get("price", 0)
        end_date = item.get("end_date", "")

        if days_left < 0:
            return f"🚨 [구독 만료] '{name}' 구독이 {-days_left}일 전에 만료되었습니다.\n📅 만료일: {end_date}\n💰 금액: {price}원"
        elif days_left == 0:
            return f"🚨 [구독 만료] 오늘은 '{name}' 구독이 만료되는 날입니다!\n📅 만료일: {end_date}\n💰 금액: {price}원"
        else:
            return f"⏰ [구독 알림] '{name}' 구독 만료까지 {days_left}일 남았습니다.\n📅 만료일: {end_date}\n💰 금액: {price}원"

    async def send_notifications_async(self):
        for note in self.check_notifications():
            delivered = False

            # 텔레그램 전송 (이벤트 루프를 막지 않게 별도 스레드)
            if self.telegram_token and note["telegram_chat_id"]:
                delivered = await asyncio.to_thread(
                    self._send_telegram, note["telegram_chat_id"], note["message"])

            # 디스코드 전송
            if self.discord_client and self.chat_channel_id:
                channel = self.discord_client.get_channel(self.chat_channel_id)
                if channel:
                    try:
                        await channel.send(note["message"])
                        delivered = True
                    except Exception as e:
                        print(f"Discord send failed: {type(e).__name__}")

            # 하나라도 성공하면 보냄으로 기록. 둘 다 실패하면 다음 주기에 다시 시도
            if delivered:
                self.mark_sent(note)

    def _send_telegram(self, chat_id, message):
        url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
        payload = {"chat_id": chat_id, "text": message}
        try:
            response = requests.post(url, json=payload, timeout=5)
        except Exception as e:
            # 예외 문구에는 토큰이 든 주소가 섞일 수 있어 종류만 남김
            print(f"Telegram send failed: {type(e).__name__}")
            return False
        if response.status_code != 200:
            print(f"Telegram send failed: HTTP {response.status_code}")
            return False
        return True

    async def ping_streamlit(self, url):
        """Streamlit 앱을 깨우기 위한 Ping (aiohttp 사용)"""
        if not url:
            return
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8"
            }
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(url, timeout=15) as resp:
                    print(f"Ping sent to {url}, Status: {resp.status}")
        except Exception as e:
            print(f"Ping failed: {e}")
