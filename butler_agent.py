import os
import re
import time
import json
import asyncio
import requests
from datetime import datetime
from dotenv import load_dotenv

# .env 파일 로드 (constants 임포트 전에 수행)
load_dotenv()

from utils.system_status import get_system_status_embed
from core.ai.service import ask_gemini, AI_NO_RESPONSE
from config.constants import STATUS_CHANNEL_ID, CHAT_CHANNEL_ID
from core.agent_manager import load_agent_config, save_agent_config, add_pending_action

# 설정
TARGET_APP = "butler"
PM2_HOME = os.getenv("PM2_HOME", f"{os.path.expanduser('~')}/.pm2")
LOG_PATH = f"{PM2_HOME}/logs/{TARGET_APP}-error.log"
LOCAL_API_URL = "http://127.0.0.1:5000/send"
CHECK_INTERVAL = 60  # 기본 60초
LOG_READ_LIMIT = 64 * 1024        # 한 번에 읽는 로그 최대 크기
REPORT_REPEAT_SEC = 6 * 60 * 60   # 같은 오류는 이 시간에 한 번만 보고
RESEND_MAX_TRIES = 5              # 전송에 실패한 진단을 다시 보내는 횟수
RESEND_MAX_ITEMS = 10             # 보관하는 미전송 진단 수

class ButlerAgent:
    def __init__(self):
        self.last_log_size = 0
        if os.path.exists(LOG_PATH):
            self.last_log_size = os.path.getsize(LOG_PATH)
        self.config = load_agent_config()
        self.reported_errors = {}  # 오류 모양 -> 마지막 보고 시각 (메모리 보관)
        self.unsent = []           # 전송에 실패한 진단 (메모리 보관)
        print(f"🚀 Butler Agent initialized. Watching {LOG_PATH}")

    def send_discord(self, content, channel_id=STATUS_CHANNEL_ID):
        """전송 요청이 받아들여지면 True."""
        if not channel_id or channel_id == 0:
            print(f"⚠️ Skipping send_discord: Invalid channel_id ({channel_id})")
            return False
            
        api_token = os.getenv("BUTLER_API_TOKEN", "")
        if not api_token.strip():
            print("⚠️ Skipping send_discord: BUTLER_API_TOKEN is empty")
            return False

        try:
            payload = {"channel_id": channel_id, "content": content}
            response = requests.post(LOCAL_API_URL, json=payload, headers={"X-Butler-Token": api_token}, timeout=5)
        except Exception as e:
            print(f"Failed to send discord message: {e}")
            return False
        if response.status_code != 200:
            print(f"Failed to send discord message: HTTP {response.status_code}")
            return False
        return True

    async def check_system(self):
        """S9 시스템 상태 모니터링 및 발열 관리 (캐시 활용)"""
        try:
            from utils.system_status import get_system_status_data
            data = get_system_status_data()
            batt_data = data.get("battery", {})
            temp = batt_data.get('temperature', 0)
            
            thermal_cfg = self.config["thermal_management"]
            if temp >= thermal_cfg["critical_temp"]:
                msg = f"""⚠️ **S9 발열 경고 ({temp}°C)**
온도 임계치를 초과했습니다. 에이전트가 작업을 지연시킵니다."""
                self.send_discord(msg)
                return True
            return False
        except Exception as e:
            print(f"System check error: {e}")
            return False

    def resend_unsent(self):
        """전송에 실패했던 진단을 다시 보냅니다 (AI 는 다시 부르지 않음)."""
        remaining = []
        for item in self.unsent:
            if self.send_discord(item["report"], CHAT_CHANNEL_ID):
                self.reported_errors.update(dict.fromkeys(item["signatures"], time.monotonic()))
                continue
            item["tries"] += 1
            if item["tries"] < RESEND_MAX_TRIES:
                remaining.append(item)
        self.unsent = remaining

    async def analyze_logs(self):
        """에러 로그 감시 및 진단 보고 (자동 수정은 하지 않음)"""
        self.resend_unsent()
        if not os.path.exists(LOG_PATH):
            return

        current_size = os.path.getsize(LOG_PATH)
        if current_size < self.last_log_size:  # 로그가 회전돼 작아짐 -> 처음부터
            self.last_log_size = 0
        if current_size == self.last_log_size:
            return

        with open(LOG_PATH, 'rb') as f:
            f.seek(self.last_log_size)
            raw = f.read(LOG_READ_LIMIT)

        self.last_log_size += len(raw)
        new_logs = raw.decode('utf-8', errors='replace')

        now = time.monotonic()
        self.reported_errors = {k: t for k, t in self.reported_errors.items() if now - t < REPORT_REPEAT_SEC}
        fresh = {}       # 아직 보고하지 않은 오류 모양
        excerpt_end = 0  # 새 오류가 마지막으로 나온 위치
        position = 0
        for line in new_logs.splitlines(keepends=True):
            position += len(line)
            if "Exception" not in line and "Error" not in line:
                continue
            signature = re.sub(r"0x[0-9a-fA-F]+|\d+", "#", line).strip()
            waiting = any(signature in item["signatures"] for item in self.unsent)
            if signature not in self.reported_errors and not waiting:
                fresh[signature] = now
                excerpt_end = position
        if not fresh:
            return

        prompt = f"""당신은 Butler AI의 시스템 관리자입니다. 다음 에러 로그를 보고 원인을 짧게 진단해 주세요. 코드를 고치지는 않습니다.

로그:
{new_logs[:excerpt_end][-1000:]}"""
        try:
            analysis_text = await ask_gemini(prompt)
            if not analysis_text or analysis_text == AI_NO_RESPONSE:
                print("Analysis skipped: no AI response")
                return  # 보고한 것으로 기록하지 않음
            action_id = add_pending_action("SELF_HEALING", analysis_text, proposed_patch=None)

            report = f"""🚨 **자가 진단 보고 (ID: {action_id})**

**[분석 결과]**
{analysis_text[:1500]}

ℹ️ 자동 수정은 하지 않습니다. 필요하면 PC 에서 수정하세요."""
            if self.send_discord(report, CHAT_CHANNEL_ID):
                self.reported_errors.update(fresh)
            else:
                self.unsent.append({"report": report, "signatures": set(fresh), "tries": 0})
                del self.unsent[:-RESEND_MAX_ITEMS]
        except Exception as e:
            print(f"Analysis handling failed: {type(e).__name__}")

    async def process_pending_actions(self):
        """예전에 '승인' 상태로 남은 항목은 확인 처리만 합니다 (수정·재시작 없음)"""
        self.config = load_agent_config()
        approved = [a for a in self.config["pending_actions"] if a["status"] == "approved"]
        if approved:
            for action in approved:
                action["status"] = "acknowledged"
            save_agent_config(self.config)

    async def run(self):
        self.send_discord("""🤖 **Butler Agent v2 가동 시작**
오류 진단 알림과 발열 관리가 켜졌습니다.""")
        
        while True:
            # 1. 시스템 체크
            is_hot = await self.check_system()
            
            # 2. 로그 체크
            await self.analyze_logs()
            
            # 3. 승인된 액션 처리
            await self.process_pending_actions()
            
            # 발열 상태에 따라 인터벌 조절
            sleep_time = CHECK_INTERVAL * 2 if is_hot else CHECK_INTERVAL
            await asyncio.sleep(sleep_time)

if __name__ == "__main__":
    # 로컬 API 서버 대기
    time.sleep(5)
    agent = ButlerAgent()
    asyncio.run(agent.run())
