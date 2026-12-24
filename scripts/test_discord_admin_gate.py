"""
Discord 관리자 제한 · 자식 프로세스 환경변수 · 비밀값 가리기 · SRT 중지 검증.
실제 Discord 접속·외부 네트워크 없이 on_message 를 가짜 메시지로 호출합니다. .env 는 읽지 않습니다.

실행:  python scripts/test_discord_admin_gate.py
"""
import asyncio
import logging
import os
import shutil
import socket
import sys
import tempfile
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False  # 테스트는 .env 를 읽지 않음

ADMIN, OTHER = 111, 222
CH = {"SRT": 1001, "NEWS": 1002, "STATUS": 1003, "CHAT": 1004, "CLI": 1005}
os.environ.update({f"{k}_CHANNEL_ID": str(v) for k, v in CH.items()})
os.environ["DISCORD_ADMIN_USER_ID"] = str(ADMIN)

# 운영 로그 파일에 쓰지 않도록 로거를 먼저 막음
for _name in ["vwap_bot_virtual_1", "vwap_bot_virtual_2", "vwap_bot_virtual_3", "vwap_bot_real",
              "vwap_bot_virtual", "vwap_bot_virtual_shadow", "vwap_bot", "butler_auth"]:
    _lg = logging.getLogger(_name)
    _lg.addHandler(logging.NullHandler())
    _lg.propagate = False
import utils.log_setup  # noqa: E402
utils.log_setup.setup_common_loggers = lambda *a, **k: None

import test_vwap_reliability as h  # noqa: E402  (VWAP DATA_DIR 임시화 + 운영 data/ 해시)

NET_ATTEMPTS = []
_connect = socket.socket.connect


def _guarded_connect(self, address, *a, **k):
    # Windows 의 asyncio 내부 연결(임의 포트 루프백)만 허용
    if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1") and address[1] != 5000:
        return _connect(self, address, *a, **k)
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _guarded_connect

import config.config_manager as conf  # noqa: E402
TMP = tempfile.mkdtemp(prefix="admin_gate_test_")
for _attr in ("KEYWORDS_FILE", "STATIONS_FILE", "QUEUE_FILE", "KTX_STATIONS_FILE", "KTX_QUEUE_FILE",
              "MODEL_FILE", "BATTERY_GUARD_FILE"):
    setattr(conf, _attr, os.path.join(TMP, os.path.basename(getattr(conf, _attr))))

import butler_pro as bp  # noqa: E402
import api.flask_app as fa  # noqa: E402
import core.agent_manager as am  # noqa: E402
import core.ai.a2a_engine as a2a  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402
from utils.security import SecurityChecker  # noqa: E402

check = h.check


class Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Channel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.sent = []

    async def send(self, content=None, **kw):
        self.sent.append(content if content is not None else kw)
        return mock.AsyncMock()

    def typing(self):
        return Typing()


class Author:
    def __init__(self, user_id, bot=False):
        self.id = user_id
        self.bot = bot


class Message:
    def __init__(self, channel, content, user_id=OTHER, bot=False, webhook_id=None):
        self.channel = Channel(CH[channel])
        self.content = content
        self.author = Author(user_id, bot)
        self.webhook_id = webhook_id


def say(*args, **kw):
    message = Message(*args, **kw)
    asyncio.run(bp.on_message(message))
    return message.channel.sent


class Spies:
    """위험한 동작을 모두 가짜로 바꾸고 호출 횟수를 셈"""

    def __init__(self, intent=None):
        self.intent = intent or {"intent": "SHELL", "command": "echo x", "thought": "t"}

    def __enter__(self):
        process = mock.AsyncMock()
        process.communicate.return_value = (b"ok", b"")
        self.mocks = {
            "analyze": mock.AsyncMock(return_value=self.intent), "gemini": mock.AsyncMock(return_value="답"),
            "a2a": mock.AsyncMock(return_value={"status": "error", "message": "x"}), "model": mock.Mock(),
            "approve": mock.Mock(return_value={"id": "1"}), "shell": mock.AsyncMock(return_value=process),
            "keywords": mock.Mock(), "stations": mock.Mock(), "ktx": mock.Mock(),
        }
        m = self.mocks
        self.patches = [
            mock.patch.object(bp, "analyze_intent", m["analyze"]), mock.patch.object(bp, "ask_gemini", m["gemini"]),
            mock.patch.object(bp.a2a_engine, "run_a2a", m["a2a"]), mock.patch.object(bp, "save_model_name", m["model"]),
            mock.patch.object(am, "resolve_action", m["approve"]),
            mock.patch.object(bp.asyncio, "create_subprocess_shell", m["shell"]),
            mock.patch.object(bp, "save_keywords", m["keywords"]), mock.patch.object(bp, "save_stations", m["stations"]),
            mock.patch.object(bp, "save_ktx_stations", m["ktx"]),
            mock.patch.object(bp, "get_system_status_embed", lambda: "상태"),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self.patches:
            p.stop()

    def calls(self):
        return {k: v.call_count for k, v in self.mocks.items() if v.call_count}


ATTACKS = [("CHAT", "안녕"), ("CHAT", "!a2a x.py"), ("CHAT", "!모델 설정 gemini-3-flash-preview"), ("CHAT", "!승인 1"),
           ("CHAT", "!help"), ("CHAT", "!구독"), ("STATUS", "아무 말"), ("CLI", "ls"), ("CLI", "!help"),
           ("NEWS", "!뉴스 추가 x"), ("NEWS", "!뉴스 삭제 x"), ("SRT", "!역 추가 x"), ("SRT", "!역 삭제 수서"),
           ("SRT", "!ktx역 추가 x"), ("SRT", "!ktx역 삭제 서울")]


def test_non_admin():
    print("\n1. 관리자가 아닌 사람")
    with Spies() as s:
        replies = {(c, t): say(c, t) for c, t in ATTACKS}
    check("A2A·셸·Gemini·의도분석·모델 변경·승인·목록 저장 호출 0회", s.calls() == {}, s.calls())
    check("CHAT·CLI·상태 채널 AI 대화는 조용히 무시",
          all(not v for (c, _), v in replies.items() if c in ("CHAT", "CLI", "STATUS")), replies)
    check("뉴스·기차 추가·삭제는 안내 한 줄",
          all(v == [bp.ADMIN_ONLY_MESSAGE] for (c, _), v in replies.items() if c in ("NEWS", "SRT")), replies)
    with Spies() as s:
        public = [say("STATUS", "배터리"), say("STATUS", "!help"), say("NEWS", "!뉴스 리스트"), say("NEWS", "!help"),
                  say("SRT", "!역 리스트"), say("SRT", "!ktx역 리스트"), say("SRT", "!help")]
    check("상태 조회·목록 조회·!help 는 누구나", all(len(v) == 1 and v != [bp.ADMIN_ONLY_MESSAGE] for v in public), public)


def test_bots_and_unset():
    print("\n2. 봇·웹훅·관리자 ID 미설정")
    with Spies() as s:
        sent = [say(c, t, user_id=ADMIN, bot=True) for c, t in ATTACKS]
        sent += [say(c, t, user_id=ADMIN, webhook_id=5) for c, t in ATTACKS]
        sent += [say("STATUS", "배터리", bot=True)]
    check("봇·웹훅 메시지는 전부 무시", s.calls() == {} and not any(sent), s.calls())
    with mock.patch.object(bp, "DISCORD_ADMIN_USER_ID", 0), Spies() as s:
        for c, t in ATTACKS:
            say(c, t, user_id=0)
            say(c, t, user_id=ADMIN)
    check("관리자 ID 0 이면 누구도 관리자가 아님", s.calls() == {}, s.calls())
    with mock.patch.object(bp, "DISCORD_ADMIN_USER_ID", 0):
        check("is_admin: ID 0 → 항상 False", bp.is_admin(0) is False and bp.is_admin(ADMIN) is False)


def test_admin_and_second_layer():
    print("\n3. 관리자 동작과 두 번째 방어")
    with Spies() as s:
        say("CLI", "ls", user_id=ADMIN)
    env = s.mocks["shell"].call_args.kwargs.get("env") if s.mocks["shell"].call_args else None
    check("관리자 CLI 셸 실행, 환경변수는 필요한 것만", env is not None and "DISCORD_ADMIN_USER_ID" not in env and "PATH" in {k.upper() for k in env},
          sorted(env or {}))
    with Spies() as s:
        say("CHAT", "!a2a x.py", user_id=ADMIN)
        say("CHAT", "!승인 1", user_id=ADMIN)
        say("CHAT", "!모델 설정 gemini-3-flash-preview", user_id=ADMIN)
        say("NEWS", "!뉴스 추가 새키워드", user_id=ADMIN)
    check("관리자는 A2A·승인·모델·키워드 변경 가능",
          all(s.mocks[k].call_count == 1 for k in ("a2a", "approve", "model", "keywords")), s.calls())
    with Spies() as s:
        asyncio.run(bp.handle_a2a_task(Message("CHAT", "x"), "x.py"))
    check("handle_a2a_task 를 직접 불러도 비관리자는 실행 안 됨", s.calls() == {}, s.calls())

    # 의도 분석 중에 권한이 사라진 상황을 만들어 '실행 직전 확인'을 검증
    answers = iter([True, False])
    with Spies() as s, mock.patch.object(bp, "is_admin", lambda user_id: next(answers)):
        say("CLI", "ls", user_id=ADMIN)
    check("셸 실행 직전에 다시 확인", s.mocks["shell"].call_count == 0, s.calls())


def test_secrets():
    print("\n4. 자식 프로세스 환경변수와 비밀값 가리기")
    fake = {"GEMINI_API_KEY": "fake-gemini-value-1234", "TOSS_CLIENT_SECRET": "fake-toss-value-5678",
            "BUTLER_API_TOKEN": "fake-butler-token-9012", "VWAP_ADMIN_PASSWORD": "fake-password-3456",
            "TELEGRAM_BOT_TOKEN": "fake-telegram-7890", "GH_PAT": "fake-ghpat-abcdef", "GITHUB_TOKEN": "fake-github-ghijkl",
            "SRT_PW": "short7x"}
    with mock.patch.dict(os.environ, fake):
        with open(os.path.join(TMP, "env_probe.py"), "w", encoding="utf-8") as f:
            f.write("import os\nprint(','.join(sorted(os.environ)))\n")
        with mock.patch.object(a2a, "WORKSPACE_DIR", TMP):
            ok, out = asyncio.run(bp.a2a_engine._execute_code("env_probe.py"))
        names = {n.upper() for n in out.split(",")}
        check("A2A 실행 코드에 API 키·토큰이 넘어가지 않음", ok and not names & set(fake) and "PATH" in names, out[:300])

        text = " / ".join(v for v in fake.values())
        masked = SecurityChecker.filter_sensitive_data(text)
        check("환경변수 값(8자 이상)을 그대로 담은 메시지는 가림",
              all(v not in masked for v in fake.values() if len(v) >= 8) and "short7x" in masked, masked)
    keys = ["TOSS_CLIENT_ID", "BUTLER_API_TOKEN", "VWAP_ADMIN_PASSWORD", "TELEGRAM_BOT_TOKEN", "GH_PAT", "GITHUB_TOKEN"]
    masked = [SecurityChecker.filter_sensitive_data(f"{k}=abc") for k in keys]
    check("새 키 이름의 KEY=VALUE 가림", all("abc" not in m for m in masked), masked)


def test_termux_env():
    print("\n4-2. Termux 실행에 필요한 환경변수")
    from utils.security import safe_subprocess_env
    fake = {"LD_PRELOAD": "p", "ANDROID_ROOT": "r", "ANDROID_DATA": "d", "BACKUP_PASSPHRASE": "fake-backup-pass-123"}
    with mock.patch.dict(os.environ, fake):
        env = safe_subprocess_env()
        masked = SecurityChecker.filter_sensitive_data("x fake-backup-pass-123 y")
    check("LD_PRELOAD·ANDROID_ROOT·ANDROID_DATA 는 넘기고 백업 암호는 넘기지 않음",
          all(env.get(k) == fake[k] for k in ("LD_PRELOAD", "ANDROID_ROOT", "ANDROID_DATA")) and "BACKUP_PASSPHRASE" not in env,
          sorted(env))
    check("백업 암호 값은 가림", "fake-backup-pass-123" not in masked, masked)


def test_srt_off():
    print("\n5. SRT 중지")
    notice = bp.SRT_DISABLED_MESSAGE
    check("SRT_ENABLED = False", bp.SRT_ENABLED is False)
    check("!help 에 SRT 는 미운영 표시", "현재 운영하지 않음" in say("SRT", "!help")[0])
    check("Discord !srt → 중지 안내", say("SRT", "!srt") == [notice] and say("SRT", "!srt", user_id=ADMIN) == [notice])
    with Spies({"intent": "TOOL", "tool_name": "SRT", "thought": "t"}):
        sent = say("CHAT", "기차 예약해줘", user_id=ADMIN)
    check("AI 가 SRT 의도로 판단해도 같은 안내", sent == [notice], sent)

    with mock.patch.object(bp.srt_reservation_loop, "start") as srt_start, \
            mock.patch.object(bp.news_loop, "start"), mock.patch.object(bp.ktx_reservation_loop, "start"), \
            mock.patch.object(bp, "start_subscription_tasks"), mock.patch.object(bp, "start_battery_guard"), \
            mock.patch.object(bp, "start_car_alerts"), mock.patch.object(bp, "start_card_alerts"), \
            mock.patch.object(bp, "start_backup_service"), \
            mock.patch.object(bp.threading, "Thread"), mock.patch.object(bp, "_tasks_started", False):
        asyncio.run(bp.on_ready())
    check("예약 루프를 시작하지 않음", srt_start.call_count == 0)

    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    with mock.patch.object(fa, "save_queue") as save:
        r = client.post("/api/srt/reserve", json={"dep": "a", "arr": "b", "date": "20261010", "time": "000000"})
    body = r.get_json()
    check("POST /api/srt/reserve → 503 srt_disabled, 저장 없음", r.status_code == 503 and body["status"] == "failed"
          and body["reason"] == "srt_disabled" and body["message"] and save.call_count == 0, body)
    check("조회 API 는 그대로", client.get("/api/srt/queue").status_code == 200)
    with mock.patch.object(fa, "render_template", return_value="ok") as render:
        client.get("/trains")
    check("/trains 템플릿에 srt_enabled=False 전달", render.call_args.kwargs.get("srt_enabled") is False, render.call_args)


def main():
    for fn in (test_non_admin, test_bots_and_unset, test_admin_and_second_layer, test_secrets, test_termux_env, test_srt_off):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            traceback.print_exc()
    print("\n6. 안전")
    check("외부 네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print(f"\n 결과: {passed}/{len(h.RESULTS)} 통과")
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
