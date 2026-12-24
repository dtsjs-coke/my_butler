import os

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

NEWS_CHANNEL_ID = int(os.getenv("NEWS_CHANNEL_ID", 0))
SRT_CHANNEL_ID = int(os.getenv("SRT_CHANNEL_ID", 0))
STATUS_CHANNEL_ID = int(os.getenv("STATUS_CHANNEL_ID", 0))
CHAT_CHANNEL_ID = int(os.getenv("CHAT_CHANNEL_ID", 0))


def _env_int_safe(name, default=0):
    """환경변수를 정수로 읽되, 형식이 잘못되면 죽지 않고 default 를 돌려준다."""
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# VWAP 자동매매 알림 전용 채널. 0(미설정/잘못된 값)이면 STATUS_CHANNEL_ID 로 대체 전송된다.
VWAP_CHANNEL_ID = _env_int_safe("VWAP_CHANNEL_ID", 0)
# 아래 두 값은 환경변수가 우선이고, 없거나 형식이 잘못되면 기존 기본값을 쓴다(S9 .env 미설정 시 알림·관리자 판정 유지용).
CLI_CHANNEL_ID = _env_int_safe("CLI_CHANNEL_ID", 1504087135827918898)
DISCORD_ADMIN_USER_ID = _env_int_safe("DISCORD_ADMIN_USER_ID", 1451625941427159124)
# 자동차 점검 알림 채널(디스코드 '자동차점검'). 0 이면 알림 끔. 채널 ID 는 비밀값이 아니라 기본값을 코드에 둔다.
CAR_CHANNEL_ID = _env_int_safe("CAR_CHANNEL_ID", 1575546490452058163)
# 카드 만료 알림 채널. 기본은 '자동차점검' 채널을 공유(사용자 결정). 0 이면 알림 끔. 따로 쓰려면 .env 에 CARD_CHANNEL_ID.
CARD_CHANNEL_ID = _env_int_safe("CARD_CHANNEL_ID", CAR_CHANNEL_ID)
# 카드 혜택 찾기 1단계(Google 검색 그라운딩) 전용 모델 (ADR-0015 보충, 2026-12-03). 무료 등급에서는 Gemini 3 계열의 그라운딩이
# 막혀 있어(2.5 flash-lite 는 하루 500회 무료로 보고됨, 미검증) 검색만 별도 모델을 쓴다. 2단계 구조화·문서 추출·질문은
# 기존대로 !모델 설정 모델(load_model_name). card_ai 는 호출할 때마다 환경변수를 다시 읽는다.
CARD_SEARCH_MODEL = os.getenv("CARD_SEARCH_MODEL", "gemini-2.5-flash-lite")
NOTI_CHANNEL_ID = CHAT_CHANNEL_ID

# SRT 는 2026-09-01 KTX 와 통합돼 기존 API 를 쓰지 않습니다. 다시 쓰려면 True.
SRT_ENABLED = False

AVAILABLE_MODELS = [
    "gemini-3.1-flash-lite-preview", # 추천: 일상 대화, 빠른 응답, 단순 요약
    "gemini-3-flash-preview",       # 추천: 일반적인 질문, 코딩 보조, 복잡한 지침 이행
    "gemini-3.1-pro-preview"        # 추천: 심층 분석, 복잡한 설계, 고도의 논리적 추론
]

# A2A 역할별 최적화 모델 티어 (무료 티어 호환성 고려)
A2A_TIERS = {
    "MANAGER": "gemini-3-flash-preview",       # 설계/아키텍처 (Flash급 지능)
    "CODER": "gemini-3-flash-preview",         # 구현/코딩 (속도와 지능 균형)
    "REVIEWER": "gemini-3.1-flash-lite-preview" # 단순 검증 (가장 빠름)
}

WORKSPACE_CONTEXT = f"""
ENVIRONMENT_INFO:
- Device: Samsung Galaxy S9 (Android)
- Terminal: Termux (Linux)
- Bot Framework: discord.py
- Local API (For standalone scripts): http://localhost:5000/send (POST, JSON: {{"channel_id": int, "content": "str"}}) - requires header X-Butler-Token (read from env BUTLER_API_TOKEN, no default), local-only
- Key Channels (Access via os.getenv):
  - CHAT_CHANNEL_ID: {CHAT_CHANNEL_ID}
  - STATUS_CHANNEL_ID: {STATUS_CHANNEL_ID}
  - VWAP_CHANNEL_ID: {VWAP_CHANNEL_ID if VWAP_CHANNEL_ID else "미설정 -> 상태 채널(STATUS_CHANNEL_ID) 사용"}
- Available Tools: termux-api, crontab, python3
- AI Capability: Gemini 3 Reasoning (Thinking Level support)
- A2A System: Role-based model routing (Pro for Manager, Flash for Coder)
- CRITICAL: Use 'os.getenv("VARIABLE_NAME")' to access all sensitive values and IDs.
- CRITICAL: DO NOT hardcode tokens, IDs, or secrets in the code.
- CRITICAL: For standalone scripts, include 'from dotenv import load_dotenv; load_dotenv()' if the .env file is in the same directory, or provide the relative path.
- CRITICAL: DO NOT use 'discord_webhook' or other external libs. Use 'requests' to call Local API.
"""
